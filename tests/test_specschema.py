"""JSON schema validation (Issue #131): schema/fabrikant-spec.schema.json.

Parity: every spec that `specs._validate_spec` accepts must also pass the
schema (no regressions). The tests here cover the schema's structural
checks (types, enums, required fields, ranges); the semantic checks
(backend registry, cron intervals, ...) stay in test_specs.py.
"""

from pathlib import Path

import pytest

from fabrikant import specs
from fabrikant.specschema import SCHEMA_PATH, load_schema, unknown_keys, validate_spec

REPO_ROOT = Path(__file__).resolve().parent.parent


def _valid_spec() -> dict:
    """Minimal valid spec."""
    return {
        "name": "p",
        "loops": {
            "l1": {
                "steps": [{"type": "shell", "cmd": "echo hi"}],
            }
        },
    }


def _with_step(step: dict) -> dict:
    spec = _valid_spec()
    spec["loops"]["l1"]["steps"] = [step]
    return spec


# ------------------------------------------------------------------ schema file
def test_schema_file_is_valid_draft_2020_12():
    from jsonschema import Draft202012Validator

    assert SCHEMA_PATH.is_file()
    Draft202012Validator.check_schema(load_schema())


# ------------------------------------------------------------------ valid specs
def test_valid_minimal_spec():
    assert validate_spec(_valid_spec()) == []


def test_validate_spec_reuses_result_by_content_and_returns_copy(monkeypatch):
    """Same content (also with different key order / other internal keys) validates once; a mutated
    returned list does not affect later results."""
    from fabrikant import specschema

    specschema._SCHEMA_CACHE.clear()
    calls = []
    validator = specschema._validator()

    class CountingValidator:
        def iter_errors(self, instance):
            calls.append(instance)
            return validator.iter_errors(instance)

    monkeypatch.setattr(specschema, "_validator", CountingValidator)
    spec = _valid_spec()
    result = validate_spec(spec)
    assert result == []
    result.append("mutated")
    reordered = {"loops": spec["loops"], "name": spec["name"], "_path": "/elsewhere"}
    assert validate_spec(reordered) == []
    assert len(calls) == 1
    changed = _with_step({"type": "shell", "cmd": 1})
    assert validate_spec(changed)
    assert len(calls) == 2


def test_validate_spec_cache_freeze_handles_containers_and_objects():
    from fabrikant import specschema

    assert specschema._freeze({"a": [1, 2], "b": (3,)}) == specschema._freeze({"b": (3,), "a": [1, 2]})
    assert specschema._freeze({1, 2}) == specschema._freeze({2, 1})
    assert specschema._freeze(b"x") == ("bytes", b"x")
    assert specschema._freeze(object())[0] == "object"


def test_validate_spec_caches_error_results_and_returns_copy():
    from fabrikant import specschema

    specschema._SCHEMA_CACHE.clear()
    spec = _with_step({"type": "shell", "cmd": 1})
    first = validate_spec(spec)
    assert first
    first.clear()
    assert validate_spec(spec)


def test_validate_spec_cache_is_bounded(monkeypatch):
    from fabrikant import specschema

    specschema._SCHEMA_CACHE.clear()
    monkeypatch.setattr(specschema, "_SCHEMA_CACHE_MAX", 3)
    for i in range(5):
        spec = _valid_spec()
        spec["description"] = f"p{i}"
        assert validate_spec(spec) == []
    assert len(specschema._SCHEMA_CACHE) == 3


def test_valid_full_spec():
    spec = _valid_spec()
    spec.update(
        {
            "description": "demo",
            "root": "/tmp/x",
            "max_parallel": 2,
            "github": "owner/repo",
            "repo": {"branch": "main", "subpath": "sub"},
            "commit_via": "api",
            "env": {"topic": "x"},
            "vars": {"repo": "owner/repo"},
            "extra_context": [{"name": "agents_md", "file": "AGENTS.md", "trusted": True}],
            "retry": {"max": 1, "backoff": ["5m"], "on": ["transient"], "max_wait": "1h"},
            "notify": {
                "slack": "https://hooks.slack.com/x",
                "webhooks": [{"name": "dd", "url": "https://x"}],
                "github_issue": True,
                "issue_labels": ["fabrikant"],
                "events": ["run_failed", "run_passed"],
            },
            "protected": ["main"],
            "x-context": {"agents-md": {"name": "agents_md", "file": "AGENTS.md"}},
        }
    )
    spec["loops"]["l1"].update(
        {
            "description": "loop",
            "tier": 2,
            "worktree": False,
            "triggers": [
                {"type": "manual"},
                {"type": "cron", "cron": "*/5 * * * *", "on_start": True},
                {"type": "on_file", "glob": "*.py", "debounce": 30},
                {"type": "on_issue", "repo": "owner/repo", "labels": ["a"], "reconcile": True},
                {"type": "on_pr", "states": ["open", "closed"], "reconcile": "head"},
                {
                    "type": "on_webhook",
                    "secret_env": "WH_SECRET",
                    "map": {"x": "$.y"},
                    "replay_protection": True,
                },
                {"type": "on_alert", "source": "sentry", "secret_env": "AL_SECRET"},
                {"type": "on_slack", "token_env": "SLACK_TOKEN", "channels": ["C0123ABC"]},
            ],
        }
    )
    assert validate_spec(spec) == []


@pytest.mark.parametrize(
    "step",
    [
        {"type": "shell", "cmd": "echo", "env": {"A": "1"}, "timeout": 5, "failure_kind": "transient"},
        {"type": "git", "branch": "b", "commit": {"add": [":/"], "message": "m"}, "push": True},
        {"type": "pr", "repo": "o/r", "title": "t", "body": "b", "labels": ["a", "b"]},
        {"type": "agent", "prompt": "p", "backend": "opencode", "model": "m", "retries": 1},
        {"type": "report", "text": "t", "write": "out.md"},
        {"type": "http", "url": "https://x", "method": "POST", "expect": {"status": 201}, "emit": {"v": "body"}},
        {"type": "llm", "prompt": "p", "untrusted": ["issue_body"], "schema": {"x": {"type": "string"}}},
        {"type": "notify", "slack": "https://x", "message": "m"},
        {"type": "state", "action": "set", "key": "k", "value": 1},
        {"type": "verify", "checks": [{"type": "shell", "cmd": "true"}]},
        {"type": "review", "model": "m", "target": "diff"},
        {"type": "pr_review", "repo": "o/r", "model": "m", "max_rounds": 2, "fix_checks": ["make test"]},
        {"type": "pr_merge", "repo": "o/r", "pr": "1", "method": "squash"},
        {
            "type": "issue",
            "action": "create",
            "repo": "o/r",
            "title": "t",
            "labels": "a,b",
            "emit": "issue_number",
            "only_if": {"label": ["a", "b"]},
            "skip_if_empty": ["x"],
        },
        {"type": "human_gate", "max_files": 10, "keywords": ["gdpr"]},
        {"type": "alert_route", "routes": {"cat": "loop2"}, "fallback": "loop3"},
        {"type": "escalation", "item": "#1", "label": "needs human"},
    ],
)
def test_valid_step_types(step):
    assert validate_spec(_with_step(step)) == []


def test_trigger_degraded_reminder_is_a_duration():
    spec = _valid_spec()
    spec["trigger_degraded_reminder"] = "7d"
    assert validate_spec(spec) == []
    for invalid in ("7 days", "1mo", "0", 90):
        spec["trigger_degraded_reminder"] = invalid
        errs = validate_spec(spec)
        assert any("trigger_degraded_reminder" in e for e in errs), invalid


def test_restart_on_lost_sandbox_is_a_boolean():
    assert validate_spec(_with_step({"type": "agent", "prompt": "p", "restart_on_lost_sandbox": True})) == []
    errs = validate_spec(_with_step({"type": "agent", "prompt": "p", "restart_on_lost_sandbox": "yes"}))
    assert any("restart_on_lost_sandbox" in e for e in errs)


def test_valid_bundled_specs():
    """Parity: all bundled specs pass the schema."""
    for f in sorted(REPO_ROOT.glob("projects/*.fabrikant.*")):
        spec = specs.load_spec(f, check_root=False)
        assert validate_spec(spec) == [], f"{f.name}: {validate_spec(spec)}"


def test_bundled_specs_have_no_unknown_keys():
    for f in sorted(REPO_ROOT.glob("projects/*.fabrikant.*")):
        assert unknown_keys(specs.load_spec(f, check_root=False)) == [], f.name


# ------------------------------------------------------------------ unknown keys (warning only)
def test_unknown_keys_at_every_level():
    spec = _with_step({"type": "shell", "cmd": "x", "sandboxd": True})
    spec["colour"] = "red"
    spec["loops"]["l1"]["exclusive_grup"] = "g"
    spec["loops"]["l1"]["triggers"] = [{"type": "cron", "cron": "* * * * *", "pol": 5}]
    spec["loops"]["l1"]["steps"].append({"type": "verify", "checks": [{"type": "shell", "cmd": "x", "tmeout": 1}]})
    assert unknown_keys(spec) == [
        "<root>: colour",
        "loops/l1/steps/0: sandboxd",
        "loops/l1/steps/1/checks/0: tmeout",
        "loops/l1/triggers/0: pol",
        "loops/l1: exclusive_grup",
    ]
    assert validate_spec(spec) == []  # still valid: only a warning


def test_unknown_keys_exempts_extensions_internal_and_yaml_on():
    spec = _valid_spec()
    spec["x-shared"] = {"anything": 1}
    spec["_path"] = "/p.yaml"
    spec["loops"]["l1"]["x-note"] = "n"
    spec["loops"]["l1"]["retry"] = {"max": 1, True: ["transient"]}  # PyYAML: unquoted `on` → True
    assert unknown_keys(spec) == []


def test_unknown_keys_respects_conditional_branches():
    """`if`/`then` sub-schemas list single keys (state: action): they must stay non-strict, or the
    condition never matches / a branch reports every other step key as unknown."""
    from fabrikant.specschema import _strict

    strict = _strict(load_schema())
    assert isinstance(strict, dict)
    for cond in strict["$defs"]["step"]["allOf"]:
        assert "additionalProperties" not in cond["if"]
        assert "additionalProperties" not in cond.get("then", {})
    assert strict["$defs"]["step"]["additionalProperties"] is False
    assert unknown_keys(_with_step({"type": "state", "action": "get", "key": "k"})) == []


def test_unknown_keys_accepts_plugin_schema_keys(monkeypatch):
    from fabrikant.steps import registry

    monkeypatch.setattr(registry, "_PLUGINS", {})
    monkeypatch.setattr(registry, "_entry_points_loaded", True)
    schema = {"type": "object", "properties": {"greeting": {"type": "string"}}}
    registry.register_step("hello", lambda ctx, step, emit: {}, schema=schema)
    assert unknown_keys(_with_step({"type": "hello", "greeting": "hi", "greting": "x"})) == [
        "loops/l1/steps/0: greting"
    ]


def test_unknown_keys_honours_plugin_pattern_properties(monkeypatch):
    """Regression: a key matching the plugin's `patternProperties` is accepted by its schema, so it
    must not be reported as ignored."""
    from fabrikant.steps import registry

    monkeypatch.setattr(registry, "_PLUGINS", {})
    monkeypatch.setattr(registry, "_entry_points_loaded", True)
    mixed = {"properties": {"label": {"type": "string"}}, "patternProperties": {"^opt_": {"type": "integer"}}}
    registry.register_step("mixed", lambda ctx, step, emit: {}, schema=mixed)
    registry.register_step("patterns", lambda ctx, step, emit: {}, schema={"patternProperties": {"^opt_": {}}})
    registry.register_step("open", lambda ctx, step, emit: {}, schema={**mixed, "additionalProperties": True})
    registry.register_step("bad", lambda ctx, step, emit: {}, schema={"patternProperties": {"(": {}}})
    assert unknown_keys(_with_step({"type": "mixed", "label": "l", "opt_foo": 1, "xopt_bar": 2})) == [
        "loops/l1/steps/0: xopt_bar"
    ]
    assert unknown_keys(_with_step({"type": "patterns", "opt_a": 1, "other": 2})) == ["loops/l1/steps/0: other"]
    assert unknown_keys(_with_step({"type": "open", "anything": 1})) == []
    assert unknown_keys(_with_step({"type": "bad", "anything": 1})) == []


def test_newly_declared_keys_keep_accepting_list_values():
    """Declaring a key must not turn a value the engine accepted (and ignored) into a spec error:
    specs written for newer versions pass `tools` as a list (claude_code)."""
    spec = _with_step({"type": "agent", "backend": "claude_code", "model": "m", "prompt": "p", "tools": ["Read"]})
    assert validate_spec(spec) == []


def test_unknown_keys_skips_plugins_without_schema(monkeypatch):
    """The scaffolded `greet` plugin reads `who` without declaring a schema: its keys are unknowable."""
    from fabrikant.steps import registry

    monkeypatch.setattr(registry, "_PLUGINS", {})
    monkeypatch.setattr(registry, "_entry_points_loaded", True)
    registry.register_step("greet", lambda ctx, step, emit: {})
    registry.register_step("required_only", lambda ctx, step, emit: {}, schema={"required": ["who"]})
    assert unknown_keys(_with_step({"type": "greet", "name": "hi", "who": "world"})) == []
    assert unknown_keys(_with_step({"type": "required_only", "who": "world"})) == []


def test_unknown_keys_accepts_backend_options():
    """Backend adapters read their own options from the step (codex sandbox, copilot tools, opencode auth)."""
    steps = [
        {"type": "agent", "prompt": "p", "backend": "codex", "sandbox": "read-only"},
        {"type": "agent", "prompt": "p", "backend": "copilot", "tools": "shell(git)"},
        {"type": "agent", "prompt": "p", "backend": "opencode", "username": "u", "password": 1234},
    ]
    for step in steps:
        assert unknown_keys(_with_step(step)) == [], step
        assert validate_spec(_with_step(step)) == [], step


def test_schema_declares_every_step_key_the_code_reads():
    """Every `step.get("…")` / `step["…"]` in steps and backends is a documented step property — a key
    the code consumes must never be warned about as ignored."""
    import re

    src = REPO_ROOT / "src" / "fabrikant"
    pattern = re.compile(r"""\bstep(?:\.get\(|\[)["']([a-z_]+)["']""")
    read = {
        key
        for path in [*(src / "steps").glob("*.py"), *(src / "backends").glob("*.py")]
        for key in pattern.findall(path.read_text(encoding="utf-8"))
    }
    assert {"sandbox", "tools", "username", "password"} <= read  # the scan sees the backend options
    assert read - set(load_schema()["$defs"]["step"]["properties"]) == set()


def test_unknown_keys_inside_object_alternatives():
    """`slack: <url> | {url: ...}`: keys of the object branch are checked, the string branch still matches."""
    spec = _with_step({"type": "notify", "message": "m", "slack": {"url": "u", "chanel": "c"}})
    spec["notify"] = {"slack": {"url": "u", "chanel": "c"}}
    assert unknown_keys(spec) == ["loops/l1/steps/0/slack: chanel", "notify/slack: chanel"]
    assert validate_spec(spec) == []
    spec = _with_step({"type": "notify", "message": "m", "slack": {"url": "u"}})
    spec["notify"] = {"slack": "u"}
    assert unknown_keys(spec) == []


# ------------------------------------------------------------------ invalid specs
def test_missing_loops():
    errs = validate_spec({"name": "p"})
    assert any("loops" in e for e in errs)


def test_loops_empty():
    errs = validate_spec({"loops": {}})
    assert errs


def test_unknown_keys_are_accepted():
    # Parity with specs._validate_spec: unknown keys are not rejected.
    assert validate_spec({**_valid_spec(), "loopz": {}}) == []
    assert validate_spec(_with_step({"type": "shell", "cmd": "echo", "bogus": 1})) == []
    spec = _valid_spec()
    spec["loops"]["l1"]["triggers"] = [{"type": "cron", "cron": "* * * * *", "bogus": 1}]
    assert validate_spec(spec) == []


def test_hosting_is_an_optional_string():
    assert validate_spec({**_valid_spec(), "hosting": "gitlab"}) == []
    assert validate_spec({**_valid_spec(), "hosting": 5})


def test_schema_and_semantic_errors_are_not_duplicated(tmp_path):
    # One error (e.g. wrong step type) must appear only once in the list.
    spec = {**_valid_spec(), "root": str(tmp_path), "commit_via": "x", "github_env_file": 5}
    spec["loops"]["l1"]["tier"] = 9
    spec["loops"]["l1"]["triggers"] = [{"type": "bogus"}]
    spec["loops"]["l1"]["steps"] = [{"type": "nope"}]
    with pytest.raises(ValueError) as exc:
        specs._validate_spec(spec)
    lines = str(exc.value).splitlines()[1:]
    for needle in ("nope", "bogus", "'x'", "tier", "github_env_file"):
        assert sum(needle in line for line in lines) == 1, (needle, lines)


@pytest.mark.parametrize(
    ("step", "needle"),
    [
        ({"type": "shell"}, "cmd"),
        ({"type": "http"}, "url"),
        ({"type": "llm"}, "prompt"),
        ({"type": "state", "action": "set"}, "key"),
        ({"type": "verify"}, "checks"),
        ({"type": "review"}, "model"),
        ({"type": "alert_route"}, "routes"),
    ],
)
def test_missing_required_step_field(step, needle):
    errs = validate_spec(_with_step(step))
    assert any(needle in e for e in errs)


@pytest.mark.parametrize(
    ("step", "needle"),
    [
        ({"type": "shell", "cmd": "x", "failure_kind": "bogus"}, "failure_kind"),
        ({"type": "state", "action": "bogus", "key": "k"}, "action"),
        ({"type": "issue", "action": "bogus"}, "action"),
        ({"type": "pr_merge", "pr": "1", "method": "fast-forward"}, "method"),
        ({"type": "http", "url": "u", "expect": {"status": "200"}}, "status"),
    ],
)
def test_bad_enum_values(step, needle):
    errs = validate_spec(_with_step(step))
    assert any(needle in e for e in errs)


def test_bad_tier_range():
    spec = _valid_spec()
    spec["loops"]["l1"]["tier"] = 5
    assert validate_spec(spec)


def test_max_parallel_non_numeric_string_rejected():
    # `vars` substitution yields numeric strings — the schema accepts those;
    # real non-numbers are rejected (the >= 1 range is checked by Python).
    spec = _valid_spec()
    spec["max_parallel"] = "abc"
    assert validate_spec(spec)
    spec["max_parallel"] = "3"  # numeric string from vars: ok
    assert validate_spec(spec) == []


def test_bad_retry_block():
    spec = _valid_spec()
    spec["retry"] = {"max": 1, "backoff": ["5x"]}
    assert any("backoff" in e for e in validate_spec(spec))


def test_extra_context_exactly_one_source():
    # two sources in one entry -> invalid
    spec = _valid_spec()
    spec["extra_context"] = [{"name": "x", "file": "a", "cmd": "b"}]
    assert validate_spec(spec)
    # no source -> invalid
    spec["extra_context"] = [{"name": "x"}]
    assert validate_spec(spec)


def test_step_type_must_be_a_string_but_membership_is_semantic():
    """Plugins extend the step types (ADR 0069): the schema checks the kind, `specs` checks membership."""
    assert validate_spec(_with_step({"type": "bogus"})) == []
    assert validate_spec(_with_step({"type": 7}))


def test_unknown_trigger_type():
    spec = _valid_spec()
    spec["loops"]["l1"]["triggers"] = [{"type": "bogus"}]
    assert any("bogus" in e for e in validate_spec(spec))


def test_on_webhook_requires_secret_env():
    spec = _valid_spec()
    spec["loops"]["l1"]["triggers"] = [{"type": "on_webhook"}]
    assert any("secret_env" in e for e in validate_spec(spec))


def test_on_slack_requires_token_and_channels():
    spec = _valid_spec()
    spec["loops"]["l1"]["triggers"] = [{"type": "on_slack", "token_env": "T"}]
    errs = validate_spec(spec)
    assert any("channels" in e for e in errs)


def test_internal_keys_are_ignored():
    """Runtime bookkeeping keys (`_path`, ...) do not disturb schema validation."""
    spec = _valid_spec()
    spec["_path"] = "/x/y.fabrikant.yaml"
    assert validate_spec(spec) == []


def test_error_paths_are_json_pointer_like():
    spec = _valid_spec()
    spec["loops"]["l1"]["steps"] = [{"type": "shell"}]
    errs = validate_spec(spec)
    assert any(e.startswith("loops/l1/steps/0") for e in errs)


# ------------------------------------------------------------------ end-to-end
def test_e2e_valid_spec_runs_through_engine(projects_dir, tmp_path):
    """A valid spec passes the schema and the engine executes it (no mocks)."""
    from fabrikant.engine import run_loop
    from fabrikant.specs import load_projects

    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "e2e.fabrikant.yaml").write_text(
        f"name: e2e\nroot: {root}\nloops:\n"
        "  hello:\n"
        "    triggers:\n"
        "      - {type: manual}\n"
        "    steps:\n"
        '      - {type: shell, name: greet, cmd: "echo e2e-ok"}\n'
        "      - {type: state, name: mark, action: set, key: ran, value: true}\n"
    )
    assert not load_projects()["e2e"].get("_error")
    rec = run_loop("e2e", "hello", trigger="test")
    assert rec["status"] == "pass"
    assert [s["name"] for s in rec["steps"]] == ["greet", "mark"]


@pytest.mark.parametrize(("lang", "message"), [("en", "Broken spec"), ("de", "Spec defekt")])
def test_e2e_invalid_spec_rejected_at_load(projects_dir, tmp_path, monkeypatch, lang, message):
    """An invalid spec is marked at load time with schema errors (pointer paths)
    and the engine refuses the run before any step starts."""
    from fabrikant.engine import run_loop
    from fabrikant.failures import SetupError
    from fabrikant.specs import load_projects

    monkeypatch.setenv("FABRIKANT_LANG", lang)
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "bad.fabrikant.yaml").write_text(
        f"name: bad\nroot: {root}\nloops:\n"
        "  broken:\n"
        "    steps:\n"
        "      - {type: shell}\n"
        "      - {type: nonexistent}\n"
    )
    err = load_projects()["bad"]["_error"]
    assert "loops/broken/steps/0" in err
    assert "nonexistent" in err
    with pytest.raises(SetupError, match=message):
        run_loop("bad", "broken", trigger="test")


def test_schema_ships_inside_the_package():
    """The schema must live in the package directory, otherwise it is missing from wheel
    installs (hatch only packs src/fabrikant)."""
    import fabrikant

    assert SCHEMA_PATH.is_file()
    assert SCHEMA_PATH.parent == Path(fabrikant.__file__).resolve().parent


# ------------------------------------------------------------------ permissions rule objects
_RULE = {"permission": "read", "pattern": "*", "action": "allow"}


@pytest.mark.parametrize(
    "step",
    [
        {"type": "agent", "prompt": "x", "permissions": [_RULE]},
        {
            "type": "review",
            "prompt": "x",
            "model": "m",
            "permissions": [_RULE, {"permission": "bash", "action": "deny"}],
        },
        {"type": "pr_review", "repo": "o/r", "model": "m", "permissions": [_RULE]},
        {"type": "pr_review", "repo": "o/r", "model": "m", "permissions": []},
    ],
)
def test_permissions_rule_objects_validate(step):
    assert validate_spec(_with_step(step)) == []


@pytest.mark.parametrize(
    "permissions",
    [
        ["bash"],
        [{"action": "allow"}],
        [{"permission": "read"}],
        [{"permission": "read", "action": "maybe"}],
        [{"permission": "read", "action": "allow", "extra": 1}],
    ],
)
@pytest.mark.parametrize("step_type", ["agent", "review", "pr_review"])
def test_permissions_invalid_rules_rejected(step_type, permissions):
    step = {"type": step_type, "prompt": "x", "model": "m", "repo": "o/r", "permissions": permissions}
    assert validate_spec(_with_step(step)) != []


def test_pr_review_repo_defaults_to_project_github():
    spec = _with_step({"type": "pr_review", "model": "m"})
    from fabrikant import specs

    spec.pop("github", None)
    with pytest.raises(ValueError, match="repo"):
        specs._validate_spec(spec)
    spec["github"] = "o/r"
    assert validate_spec(spec) == []
    with pytest.raises(ValueError) as exc:
        specs._validate_spec(spec)
    assert "pr_review" not in str(exc.value)


def test_with_default_repo():
    from fabrikant.specs import with_default_repo

    spec = {"github": "o/r"}
    for typ in ("pr", "pr_review", "pr_merge", "issue", "human_gate", "escalation"):
        assert with_default_repo(spec, {"type": typ})["repo"] == "o/r"
        assert with_default_repo(spec, {"type": typ, "repo": "a/b"})["repo"] == "a/b"
    assert "repo" not in with_default_repo(spec, {"type": "shell"})
    assert "repo" not in with_default_repo({}, {"type": "pr"})


def test_with_default_repo_recurses_into_verify_checks():
    from fabrikant.specs import with_default_repo

    step = {"type": "verify", "checks": [{"type": "pr"}, {"type": "shell"}, {"type": "pr", "repo": "a/b"}, "x"]}
    out = with_default_repo({"github": "o/r"}, step)
    assert out["checks"][0]["repo"] == "o/r"
    assert "repo" not in out["checks"][1]
    assert out["checks"][2]["repo"] == "a/b"
    assert out["checks"][3] == "x"


def test_nested_pr_review_in_verify_needs_repo_or_project_github():
    from fabrikant import specs

    spec = _with_step({"type": "verify", "checks": [{"type": "pr_review", "model": "m"}]})
    spec.pop("github", None)
    with pytest.raises(ValueError, match="repo"):
        specs._validate_spec(spec)
    spec["github"] = "o/r"
    with pytest.raises(ValueError) as exc:  # only the unrelated root error remains
        specs._validate_spec(spec)
    assert "pr_review" not in str(exc.value)


def test_doubly_nested_pr_review_needs_repo_or_project_github():
    from fabrikant import specs

    inner = {"type": "verify", "checks": [{"type": "pr_review", "model": "m"}]}
    spec = _with_step({"type": "verify", "checks": [inner]})
    spec.pop("github", None)
    with pytest.raises(ValueError, match="repo"):
        specs._validate_spec(spec)
