"""Spec sources, path resolution, vars, loop templates (ADR 0047)."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from fabrikant import cli, config, spec_expand, spec_sources, specs
from fabrikant.steps.agent import _step_agent

LOOP = "loops:\n  l1:\n    steps:\n      - type: shell\n        cmd: echo hi\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _spec_text(tmp_path, name=None) -> str:
    return (f"name: {name}\n" if name else "") + f"root: {tmp_path}\n" + LOOP


# ---------------------------------------------------------------- Search path
def test_search_order_env_then_data_then_registered_then_bundled(tmp_path, monkeypatch, projects_dir):
    env_dir, repo, bundled = tmp_path / "envdir", tmp_path / "repo", tmp_path / "_bundled-projects"
    _write(env_dir / "a.fabrikant.yaml", _spec_text(tmp_path))
    _write(projects_dir / "b.fabrikant.yaml", _spec_text(tmp_path))
    _write(repo / ".fabrikant" / "fabrikant.yaml", _spec_text(tmp_path))
    _write(bundled / "d.fabrikant.yaml", _spec_text(tmp_path))
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, f"{env_dir}:")
    spec_sources.register_target(repo)
    names = [spec_sources.default_name(f) for f in spec_sources.spec_files()]
    assert names == ["a", "b", "repo", "d"]


def test_search_dirs_dedupes_and_skips_empty_entries(tmp_path, monkeypatch, projects_dir):
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, f"{projects_dir}::{projects_dir}")
    assert spec_sources.search_dirs().count(projects_dir) == 1


def test_env_entry_may_be_target_repo(tmp_path, monkeypatch):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", _spec_text(tmp_path))
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, str(repo))
    assert spec_sources.spec_files() == [repo / ".fabrikant" / "fabrikant.yaml"]


def test_json_specs_listed_after_yaml(tmp_path, projects_dir):
    _write(projects_dir / "z.fabrikant.yaml", "")
    _write(projects_dir / "a.fabrikant.json", "{}")
    assert [f.name for f in spec_sources.spec_files()] == ["z.fabrikant.yaml", "a.fabrikant.json"]


# ---------------------------------------------------------------- Target-repo spec + registration
def test_target_spec_defaults_name_and_root_to_repo(tmp_path):
    repo = tmp_path / "myapp"
    f = _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec = specs.load_spec(f)
    assert spec["name"] == "myapp" and spec["root"] == str(repo)


def test_register_target_is_idempotent_and_persisted(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    spec_sources.register_target(repo)
    assert spec_sources.registered_targets() == [repo.resolve()]


def test_register_target_requires_spec(tmp_path):
    with pytest.raises(ValueError, match="Keine Spec"):
        spec_sources.register_target(tmp_path)


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def test_register_target_excludes_harness_dirs_locally(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("# keep me\n/other/\n", encoding="utf-8")
    _git(repo, "add", ".fabrikant/fabrikant.yaml")
    _git(repo, "commit", "-q", "-m", "spec")
    tracked_before = _git(repo, "status", "--porcelain")

    spec_sources.register_target(repo)
    spec_sources.register_target(repo)  # idempotent

    lines = exclude.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["# keep me", "/other/"]
    assert lines.count("/.fabrikant-session/") == 1
    assert lines.count("/.fabrikant-harness/") == 1
    for probe in (".fabrikant-session/review/in.json", ".fabrikant-harness/plan.json"):
        _git(repo, "check-ignore", probe)
    assert _git(repo, "status", "--porcelain") == tracked_before


def test_register_target_non_git_creates_no_exclude(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    assert not (repo / ".git").exists()
    assert spec_sources.registered_targets() == [repo.resolve()]


def test_registered_targets_tolerates_broken_registry():
    assert spec_sources.registered_targets() == []
    config.REGISTRY_FILE.parent.mkdir(parents=True)
    config.REGISTRY_FILE.write_text("{broken")
    assert spec_sources.registered_targets() == []
    config.REGISTRY_FILE.write_text(json.dumps(["/x", 3]))
    assert spec_sources.registered_targets() == [Path("/x")]


@pytest.mark.parametrize("data", ["123", '"foo"', '{"a": "/x"}', "null"])
def test_registered_targets_ignores_non_list_registry(data):
    config.REGISTRY_FILE.parent.mkdir(parents=True)
    config.REGISTRY_FILE.write_text(data)
    assert spec_sources.registered_targets() == []


def test_register_target_write_is_atomic(tmp_path, monkeypatch):
    """A crash while writing (before the rename) leaves the existing registry intact."""
    first, second = tmp_path / "a", tmp_path / "b"
    for repo in (first, second):
        _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(first)
    before = config.REGISTRY_FILE.read_text()

    def crash(self, *a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", crash)
    with pytest.raises(OSError):
        spec_sources.register_target(second)
    assert config.REGISTRY_FILE.read_text() == before


def test_cli_project_add(tmp_path, capsys):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "add", str(repo)])
    assert "registriert" in capsys.readouterr().out
    assert specs.load_projects()["svc"]["root"] == str(repo.resolve())
    with pytest.raises(SystemExit):
        cli.main(["project", "add", str(tmp_path / "empty")])


def test_cli_project_add_paused(tmp_path, capsys):
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "add", str(repo), "--paused"])
    assert "pausiert" in capsys.readouterr().out
    assert pause.effective_state("svc", "l1") == "paused"
    assert pause.audit_entries()[-1]["actor"].startswith("cli:")
    # Already registered projects can be paused with the same command.
    cli.main(["resume", "svc"])
    cli.main(["project", "add", str(repo), "--paused"])
    assert pause.effective_state("svc", "l1") == "paused"


def test_register_target_paused_rolls_back_registry_on_failure(tmp_path, monkeypatch):
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(pause, "set_state", boom)
    with pytest.raises(RuntimeError):
        spec_sources.register_target(repo, paused=True, actor="t")
    assert spec_sources.registered_targets() == []
    assert not config.REGISTRY_FILE.exists()


def test_register_target_paused_restores_existing_registry_on_failure(tmp_path, monkeypatch):
    from fabrikant import pause

    first, second = tmp_path / "a", tmp_path / "b"
    for repo in (first, second):
        _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(first)
    before = config.REGISTRY_FILE.read_text()

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(pause, "set_state", boom)
    with pytest.raises(RuntimeError):
        spec_sources.register_target(second, paused=True, actor="t")
    assert spec_sources.registered_targets() == [first.resolve()]
    assert config.REGISTRY_FILE.read_text() == before


def test_register_target_paused_rejects_broken_spec_without_registering(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", "loops: {l1: {steps: [{type: nope}]}}\n")
    with pytest.raises(ValueError):
        spec_sources.register_target(repo, paused=True)
    assert spec_sources.registered_targets() == []


def test_register_target_paused_persists_pause_before_registry(tmp_path, monkeypatch):
    """A scheduler tick between registry write and pause must never see the project active."""
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    write = spec_sources._write_registry
    seen = []

    def checking_write(roots):
        seen.append(pause.effective_state("svc", "l1"))
        write(roots)

    monkeypatch.setattr(spec_sources, "_write_registry", checking_write)
    spec_sources.register_target(repo, paused=True, actor="t")
    assert seen == ["paused"]
    assert pause.effective_state("svc", "l1") == "paused"


def test_register_target_paused_rolls_back_pause_when_registry_write_fails(tmp_path, monkeypatch):
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)

    def boom(roots):
        raise OSError("disk full")

    monkeypatch.setattr(spec_sources, "_write_registry", boom)
    with pytest.raises(OSError):
        spec_sources.register_target(repo, paused=True, actor="t")
    assert spec_sources.registered_targets() == []
    assert pause.effective_state("svc", "l1") == "active"


# ---------------------------------------------------------------- Conflicts
def test_conflict_first_source_wins_and_is_reported(tmp_path, monkeypatch, projects_dir):
    env_dir = tmp_path / "envdir"
    _write(env_dir / "dup.fabrikant.yaml", _spec_text(tmp_path, "dup") + "description: env\n")
    _write(projects_dir / "dup.fabrikant.yaml", _spec_text(tmp_path, "dup") + "description: data\n")
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, str(env_dir))
    projects, conflicts = specs.collect_projects()
    assert projects["dup"]["description"] == "env"
    assert len(conflicts) == 1 and "dup" in conflicts[0] and str(projects_dir) in conflicts[0]


def test_validate_exits_nonzero_on_conflict(tmp_path, monkeypatch, projects_dir, capsys):
    env_dir = tmp_path / "envdir"
    _write(env_dir / "dup.fabrikant.yaml", _spec_text(tmp_path, "dup"))
    _write(projects_dir / "dup.fabrikant.yaml", _spec_text(tmp_path, "dup"))
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, str(env_dir))
    with pytest.raises(SystemExit) as e:
        cli.cmd_validate(argparse.Namespace(specs=[], offline=False))
    assert e.value.code == 1
    assert "mehrfach" in capsys.readouterr().out


def test_validate_ok_without_conflict(tmp_path, projects_dir, capsys):
    _write(projects_dir / "ok.fabrikant.yaml", _spec_text(tmp_path))
    with pytest.raises(SystemExit) as e:
        cli.cmd_validate(argparse.Namespace(specs=[], offline=False))
    assert e.value.code == 0 and "ok" in capsys.readouterr().out


def test_broken_spec_is_kept_with_error(tmp_path, projects_dir):
    _write(projects_dir / "bad.fabrikant.yaml", "- nope\n")
    assert "Mapping" in specs.load_projects()["bad"]["_error"]


# ---------------------------------------------------------------- Path resolution
def test_resolve_relative_prefers_spec_dir_then_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _write(home / "prompts" / "p.md", "home")
    monkeypatch.setattr(config, "FABRIKANT_HOME", home)
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    assert spec_sources.resolve_relative("prompts/p.md", spec) == home / "prompts" / "p.md"
    local = _write(spec.parent / "prompts" / "p.md", "local")
    assert spec_sources.resolve_relative("prompts/p.md", spec) == local
    assert spec_sources.resolve_relative("prompts/p.md", None) == home / "prompts" / "p.md"
    assert spec_sources.resolve_relative(local, spec) == local  # absolute stays absolute


def test_agent_prompt_file_relative_to_spec(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    monkeypatch.delenv("FABRIKANT_AGENT_BACKEND", raising=False)
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    _write(spec.parent / "p.md", "Hello {who}")
    ctx = {"spec_path": str(spec), "who": "World", "project": "p", "run_id": "r"}
    res = _step_agent(ctx, {"prompt_file": "p.md"}, lambda m: None)
    assert res["summary"] == "skipped (no agent backend)"  # prompt was read, no backend configured


def test_agent_prompt_file_missing_reports_home_path(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    res = _step_agent({"spec_path": str(tmp_path / "x.fabrikant.yaml")}, {"prompt_file": "nope.md"}, lambda m: None)
    assert not res["ok"] and str(tmp_path / "home" / "nope.md") in res["summary"]


# ---------------------------------------------------------------- vars
def test_substitute_only_known_keys_and_keeps_types():
    out = spec_expand.substitute(
        {"a": "x/{repo}/{issue_number}", "b": "{labels}", "c": ["{n}", 5], "d": "{repo}"},
        {"repo": "o/r", "labels": ["p0"], "n": 3},
    )
    assert out == {"a": "x/o/r/{issue_number}", "b": ["p0"], "c": [3, 5], "d": "o/r"}


def test_vars_applied_to_whole_spec(tmp_path):
    f = _write(
        tmp_path / "v.fabrikant.yaml",
        f"vars: {{repo: o/r}}\nroot: {tmp_path}\ngithub: '{{repo}}'\n"
        "loops:\n  l1:\n    triggers: [{type: on_pr, repo: '{repo}'}]\n    steps:\n"
        "      - {type: shell, cmd: 'echo {repo} {issue_number}'}\n",
    )
    spec = specs.load_spec(f)
    assert spec["github"] == "o/r"
    assert spec["loops"]["l1"]["triggers"][0]["repo"] == "o/r"
    assert spec["loops"]["l1"]["steps"][0]["cmd"] == "echo o/r {issue_number}"


def test_substitute_copies_container_values():
    labels = ["p0", "p1"]
    out = spec_expand.substitute({"a": "{labels}", "b": "{labels}"}, {"labels": labels})
    out["a"].append("p9")
    assert labels == ["p0", "p1"] and out["b"] == ["p0", "p1"]


def test_chained_vars_resolved():
    spec = spec_expand.expand_spec(
        yaml.safe_load("vars: {a: '{b}-x', b: '{c}', c: v, l: '{ls}', ls: [1, 2]}\ngithub: '{a}'\nx: '{l}'")
    )
    assert spec["github"] == "v-x" and spec["x"] == [1, 2]


@pytest.mark.parametrize("cycle", ["{a: '{a}'}", "{a: '{b}', b: 'x{a}'}"])
def test_cyclic_vars_rejected(cycle):
    with pytest.raises(ValueError, match="zyklische Referenz"):
        spec_expand.expand_spec(yaml.safe_load(f"vars: {cycle}"))


@pytest.mark.parametrize("bad", ["[1]", "{project: x}", "{'a b': 1}"])
def test_invalid_vars_rejected(bad):
    with pytest.raises(ValueError, match="vars"):
        spec_expand.expand_spec(yaml.safe_load(f"vars: {bad}"))


# ---------------------------------------------------------------- Templates
def _template(tmp_path, name="t", body=None) -> Path:
    body = body or (
        "params: {repo: null, mode: fast, label: ready}\n"
        "loop:\n  tier: 1\n  description: d\n"
        "  triggers: [{type: on_issue, repo: '{repo}', labels: ['{label}']}]\n"
        "  steps:\n    - {name: a, type: shell, cmd: 'echo {mode} {issue_number}'}\n"
        "    - {name: b, type: shell, cmd: 'echo b'}\n"
    )
    return _write(tmp_path / "templates" / f"{name}.loop.yaml", body)


def _expand(tmp_path, loops: str, extra="") -> dict:
    data = yaml.safe_load(f"{extra}\nloops:\n{loops}")
    return spec_expand.expand_spec(data, tmp_path / "x.fabrikant.yaml")["loops"]


def test_template_params_precedence_with_over_vars_over_default(tmp_path):
    _template(tmp_path)
    loops = _expand(
        tmp_path,
        "  l1: {use: t, with: {mode: slow}}\n  l2: {use: t}\n",
        "vars: {repo: o/r, mode: vars}",
    )
    assert loops["l1"]["steps"][0]["cmd"] == "echo slow {issue_number}"
    assert loops["l2"]["steps"][0]["cmd"] == "echo vars {issue_number}"
    trig = loops["l1"]["triggers"][0]
    assert trig["repo"] == "o/r" and trig["labels"] == ["ready"]
    assert "use" not in loops["l1"] and "with" not in loops["l1"]


def test_template_default_used_without_override(tmp_path):
    _template(tmp_path)
    loops = _expand(tmp_path, "  l1: {use: t, with: {repo: a/b}}\n")
    assert loops["l1"]["steps"][0]["cmd"].startswith("echo fast")


def test_template_missing_required_param(tmp_path):
    _template(tmp_path)
    with pytest.raises(ValueError, match="braucht Parameter: repo"):
        _expand(tmp_path, "  l1: {use: t}\n")


def test_template_loop_keys_override(tmp_path):
    _template(tmp_path)
    loops = _expand(tmp_path, "  l1: {use: t, with: {repo: a/b}, tier: 3, description: custom}\n")
    assert loops["l1"]["tier"] == 3 and loops["l1"]["description"] == "custom"


def test_template_insert_steps_after(tmp_path):
    _template(tmp_path)
    loops = _expand(
        tmp_path,
        "  l1:\n    use: t\n    with: {repo: a/b}\n    insert:\n"
        "      - {after: a, steps: [{name: x, type: shell, cmd: 'echo {mode}'}]}\n",
    )
    steps = loops["l1"]["steps"]
    assert [s["name"] for s in steps] == ["a", "x", "b"]
    assert steps[1]["cmd"] == "echo fast"


@pytest.mark.parametrize(
    ("insert", "msg"),
    [
        ("{after: a}", "insert erwartet"),
        ("{steps: []}", "insert erwartet"),
        ("{after: 5, steps: []}", "insert erwartet"),
        ("[1]", "insert erwartet"),
        ("[{after: zzz, steps: []}]", "kein Step"),
        ("5", "Liste"),
    ],
)
def test_template_insert_errors(tmp_path, insert, msg):
    _template(tmp_path)
    ins = insert if insert.startswith("[") or insert == "5" else f"[{insert}]"
    with pytest.raises(ValueError, match=msg):
        _expand(tmp_path, f"  l1: {{use: t, with: {{repo: a/b}}, insert: {ins}}}\n")


def test_template_unknown_and_unsafe_names(tmp_path):
    for name in ("nope", "../t", 5):
        with pytest.raises(ValueError, match="nicht gefunden"):
            _expand(tmp_path, f"  l1: {{use: '{name}'}}\n")


def test_template_insert_without_after_and_unnamed_step(tmp_path):
    """Unnamed template step + insert without after → ValueError instead of KeyError."""
    _template(tmp_path, body="params: {}\nloop:\n  steps:\n    - {type: shell, cmd: x}\n")
    with pytest.raises(ValueError, match="insert erwartet"):
        _expand(tmp_path, "  l1: {use: t, insert: [{steps: [{type: shell, cmd: y}]}]}\n")


def test_template_insert_with_own_steps_rejected(tmp_path):
    _template(tmp_path)
    with pytest.raises(ValueError, match="insert kann nicht mit eigenen steps"):
        _expand(
            tmp_path,
            "  l1:\n    use: t\n    with: {repo: a/b}\n    steps: [{name: own, type: shell, cmd: x}]\n"
            "    insert: [{after: b, steps: [{type: shell, cmd: y}]}]\n",
        )


@pytest.mark.parametrize("key", ["bas", "modell"])
def test_template_unknown_with_key_rejected(tmp_path, key):
    _template(tmp_path)
    with pytest.raises(ValueError, match=f"kennt with-Parameter nicht: {key}"):
        _expand(tmp_path, f"  l1: {{use: t, with: {{repo: a/b, {key}: x}}}}\n")


def test_template_with_key_used_only_as_placeholder_or_in_insert(tmp_path):
    """with keys without a params entry are allowed when the template or insert references them."""
    _template(tmp_path)
    loops = _expand(
        tmp_path,
        "  l1:\n    use: t\n    with: {repo: a/b, issue_number: 7, extra: z}\n"
        "    insert: [{after: a, steps: [{name: x, type: shell, cmd: 'echo {extra}'}]}]\n",
    )
    assert loops["l1"]["steps"][0]["cmd"] == "echo fast 7"
    assert loops["l1"]["steps"][1]["cmd"] == "echo z"


def test_template_with_must_be_mapping(tmp_path):
    _template(tmp_path)
    with pytest.raises(ValueError, match="with muss"):
        _expand(tmp_path, "  l1: {use: t, with: [1]}\n")


@pytest.mark.parametrize("body", ["- x\n", "loop: 3\n", "loop: {}\nparams: [1]\n"])
def test_template_malformed(tmp_path, body):
    _template(tmp_path, body=body)
    with pytest.raises(ValueError, match="Template"):
        _expand(tmp_path, "  l1: {use: t}\n")


def test_template_lookup_order(tmp_path, monkeypatch):
    spec_t = _template(tmp_path / "spec")
    user_t = _template(tmp_path / "user")
    bundled_t = _template(tmp_path / "bundled")
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_t.parent)
    monkeypatch.setattr(config, "TEMPLATES_DIR", bundled_t.parent)
    spec = tmp_path / "spec" / "x.fabrikant.yaml"
    assert spec_expand.find_template("t", spec) == spec_t
    assert spec_expand.find_template("t", None) == user_t
    user_t.unlink()
    assert spec_expand.find_template("t", None) == bundled_t


# ---------------------------------------------------------------- Bundled templates / dogfooding spec
ROOT = Path(__file__).resolve().parent.parent
SECOND_PROJECT = """\
name: app
root: {root}
github: acme/app
vars: {{repo: acme/app, builder_model: test-builder, reviewer_model: test-reviewer}}
loops:
  develop:
    use: develop
    with: {{prompt_file: develop.prompt.md, lint_cmd: make lint, test_cmd: make test}}
  review-pr: {{use: review-pr, with: {{prompt_file: review.prompt.md}}}}
"""


def test_second_project_in_few_lines_uses_bundled_templates(tmp_path, monkeypatch):
    text = SECOND_PROJECT.format(root=tmp_path)
    assert len(text.splitlines()) <= 10 + 3  # spec core ≤ 10 lines (+ name/root/github)
    # Referenced prompts must exist next to the spec: load refuses a missing prompt_file (ADR 0075 stage 2).
    _write(tmp_path / "develop.prompt.md", "builder prompt\n")
    _write(tmp_path / "review.prompt.md", "reviewer prompt\n{target}\n")
    spec = specs.load_spec(_write(tmp_path / "app.fabrikant.yaml", text))
    dev, rev = spec["loops"]["develop"], spec["loops"]["review-pr"]
    assert [s["name"] for s in dev["steps"]] == [
        "prepare", "changes", "autofix", "lint", "test", "ship", "pr", "review", "gate", "merge",
    ]  # fmt: skip
    assert dev["triggers"][0]["repo"] == "acme/app" and dev["triggers"][0]["poll"] == 60
    assert dev["steps"][3]["cmd"] == "make lint"
    assert dev["steps"][1]["model"] == "test-builder"
    assert "acme/app" not in rev["steps"][0]["prompt_file"]
    assert rev["triggers"][0] == {
        "type": "on_pr", "repo": "acme/app", "labels": ["fabrikant"], "exclude_labels": ["needs human"],
        "poll": 300, "reconcile": "head",
    }  # fmt: skip


def test_bundled_templates_missing_required_params_fail(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="braucht Parameter"):
        _expand(tmp_path, "  d: {use: develop}\n")


def test_fabrikant_spec_has_no_hardcoded_repo_outside_vars():
    raw = yaml.safe_load((ROOT / "projects" / "fabrikant.fabrikant.yaml").read_text())
    body = {k: v for k, v in raw.items() if k != "vars"}
    assert "didaskomathetes/fabrikant" not in json.dumps(body)
    assert raw["vars"]["repo"] == "didaskomathetes/fabrikant"


def test_fabrikant_spec_expands_with_bundled_templates(monkeypatch):
    path = ROOT / "projects" / "fabrikant.fabrikant.yaml"
    raw = yaml.safe_load(path.read_text())
    spec = spec_expand.expand_spec(raw, path)
    assert [s["name"] for s in spec["loops"]["develop"]["steps"]][:5] == [
        "prepare",
        "changes",
        "check-adr",
        "autofix",
        "lint",
    ]
    assert spec["loops"]["develop"]["triggers"][0]["labels"] == ["ready for development"]
    assert spec["loops"]["review-pr"]["steps"][0]["model"] == raw["vars"]["reviewer_model"]
    assert spec["loops"]["pr-reply"]["steps"][0]["model"] == spec["loops"]["develop"]["steps"][1]["model"]


def test_fabrikant_spec_builder_model_differs_from_reviewer_model():
    """Cold Critic (ADR 0001/0003): builder model ≠ reviewer model — the
    runtime check in `pr_review`/`review` must not fail on the dogfooding configuration.
    The reviewer runs without Copilot (opencode + local Qwen)."""
    raw = yaml.safe_load((ROOT / "projects" / "fabrikant.fabrikant.yaml").read_text())
    v = raw["vars"]
    assert v["builder_model"].strip() != v["reviewer_model"].strip()
    assert v["reviewer_backend"] == "opencode"
    assert "copilot" not in (v["reviewer_backend"], v["reviewer_model"], v["gate_provider"])
    assert v["gate_provider"] == "llama-cpp"
    assert raw["max_parallel"] == 1  # the llama.cpp server handles only one connection


def test_fabrikant_spec_review_steps_use_opencode_not_copilot(monkeypatch):
    """The expanded review steps (develop/pr_review + review-pr) use
    `reviewer_backend` (opencode), not the template default `copilot` —
    regression: `with:` passes only `reviewer_model`; `reviewer_backend` comes
    from `vars` (ADR 0047: vars override template defaults)."""
    path = ROOT / "projects" / "fabrikant.fabrikant.yaml"
    raw = yaml.safe_load(path.read_text())
    spec = spec_expand.expand_spec(raw, path)
    review = [s for s in spec["loops"]["develop"]["steps"] if s["name"] == "review"][0]
    gate = [s for s in spec["loops"]["develop"]["steps"] if s["name"] == "gate"][0]
    rp = spec["loops"]["review-pr"]["steps"][0]
    for step in (review, rp):
        assert step["backend"] == "opencode"
        assert step["model"] == raw["vars"]["reviewer_model"]
    assert gate["provider"] == "llama-cpp"


# ---------------------------------------------------------------- spec_path / config
def test_spec_path_reuses_given_projects(tmp_path, monkeypatch):
    def no_reload():
        raise AssertionError("load_projects must not run again")

    monkeypatch.setattr(specs, "load_projects", no_reload)
    spec = tmp_path / "a.fabrikant.yaml"
    assert specs.spec_path("a", {"a": {"_path": str(spec)}}) == spec
    assert specs.spec_path("b", {}) == config.PROJECTS_DIR / "b.fabrikant.yaml"


def test_fabrikant_data_from_env_file(tmp_path):
    """FABRIKANT_DATA from fabrikant.env affects the path constants (env file loaded before the constants)."""
    home, data = tmp_path / "home", tmp_path / "data"
    _write(home / "fabrikant.env", f"FABRIKANT_DATA={data}\n")
    # Drop the suite-wide opt-out: this test is about loading an env file.
    skipped = ("FABRIKANT_DATA", config.NO_ENV_FILE_VAR)
    env = {k: v for k, v in os.environ.items() if k not in skipped} | {"FABRIKANT_HOME": str(home)}
    out = subprocess.run(
        [sys.executable, "-c", "from fabrikant import config; print(config.PROJECTS_DIR)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == str(data / "projects")


# ---------------------------------------------------------------- Packaged helper scripts (ADR 0107)
def _packaged(tmp_path, monkeypatch, **files):
    """Point the packaged scripts at a temp directory (no checkout fallback)."""
    packaged = tmp_path / "packaged"
    for name, content in files.items():
        path = packaged / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    monkeypatch.setattr(config, "SCRIPTS_DIR", packaged / "scripts")
    return packaged / "scripts"


def test_packaged_script_wins_over_old_spec_directory_copy(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    old = spec.parent / "scripts" / "scan.sh"
    old.parent.mkdir(parents=True)
    old.write_text("old\n")
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    assert spec_sources.resolve_relative("scripts/scan.sh", spec) == packaged / "scan.sh"
    resolved = spec_sources.resolve_script_references("bash scripts/scan.sh", spec)
    assert resolved.command == f"bash {packaged / 'scan.sh'}"
    assert resolved.rewrites[0].resolved == str(packaged / "scan.sh")


def test_deployment_owned_script_in_spec_directory_is_kept(tmp_path, monkeypatch):
    _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    custom = spec.parent / "scripts" / "custom.sh"
    custom.parent.mkdir(parents=True)
    custom.write_text("echo custom\n")
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    assert spec_sources.resolve_relative("scripts/custom.sh", spec) == custom
    assert spec_sources.resolve_helper_paths(["custom.sh"], spec) == [str(custom)]
    assert spec_sources.resolve_relative("scripts/missing.sh", spec) == tmp_path / "home" / "scripts" / "missing.sh"


def test_shipped_script_path_refuses_escapes_and_absolute(tmp_path, monkeypatch):
    _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    assert spec_sources.shipped_script_path("scripts/../secret") is None
    assert spec_sources.shipped_script_path("/etc/passwd") is None
    assert spec_sources.shipped_script_path("prompts/p.md") is None
    assert spec_sources.shipped_script_path("scripts/missing.sh") is None
    assert spec_sources.shipped_script_path("scripts") is None


def test_shipped_scripts_dirs_adds_checkout_and_respects_monkeypatch(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    (checkout / "src" / "fabrikant").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("")
    (checkout / "scripts").mkdir()
    original = config.PACKAGE_DIR / "scripts"
    monkeypatch.setattr(config, "SCRIPTS_DIR", original)
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", checkout)
    assert config.shipped_scripts_dirs() == (original, checkout / "scripts")
    assert config.shipped_scripts_dir() == checkout / "scripts"
    custom = tmp_path / "custom"
    monkeypatch.setattr(config, "SCRIPTS_DIR", custom)
    assert config.shipped_scripts_dirs() == (custom,)
    assert config.shipped_scripts_dir() == custom

    no_checkout = tmp_path / "plain"
    no_checkout.mkdir()
    monkeypatch.setattr(config, "SCRIPTS_DIR", original)
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", no_checkout)
    assert config.shipped_scripts_dirs() == (original,)
    assert config.shipped_scripts_dir() == original


def test_is_shipped_script_matches_files_in_packaged_directories(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    assert spec_sources.is_shipped_script(packaged / "scan.sh")
    other = tmp_path / "other.sh"
    other.write_text("x")
    assert not spec_sources.is_shipped_script(other)


def test_script_drift_warnings_report_differing_packaged_copy(tmp_path, monkeypatch):
    packaged = _packaged(
        tmp_path,
        monkeypatch,
        **{"scan.sh": "new\n", "sub/helper.py": "new\n", "same.sh": "same\n"},
    )
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    scripts = spec.parent / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "scan.sh").write_text("old\n")
    (scripts / "sub").mkdir()
    (scripts / "sub" / "helper.py").write_text("old\n")
    (scripts / "same.sh").write_text("same\n")
    (scripts / "custom.sh").write_text("custom\n")
    warnings = spec_sources.script_drift_warnings(spec)
    assert len(warnings) == 2
    assert any("scripts/scan.sh" in w and str(packaged / "scan.sh") in w for w in warnings)
    assert any("scripts/sub/helper.py" in w for w in warnings)


@pytest.mark.parametrize("name", ["pr-status.py", "wait-ci.py"])
def test_script_drift_warnings_ignore_compatibility_shim_for_packaged_copy(tmp_path, monkeypatch, name):
    packaged = _packaged(tmp_path, monkeypatch, **{name: "canonical\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    scripts = spec.parent / "scripts"
    scripts.mkdir(parents=True)
    shim = Path(__file__).resolve().parent.parent / "scripts" / name
    (scripts / name).write_text(shim.read_text())
    assert (scripts / name).read_bytes() != (packaged / name).read_bytes()
    assert spec_sources.script_drift_warnings(spec) == []
    assert spec_sources._is_packaged_shim(scripts / name, name) is True


def test_script_drift_warnings_report_stale_copy_that_is_neither_shim_nor_packaged(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"pr-status.py": "canonical\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    scripts = spec.parent / "scripts"
    scripts.mkdir(parents=True)
    # A stale copy that has the shim marker but points at a different packaged helper is real drift.
    (scripts / "pr-status.py").write_text(
        '"""Compatibility shim: the helper lives in the package."""\n'
        'PACKAGED_SCRIPT = CHECKOUT / "src" / "fabrikant" / "scripts" / "other.py"\n'
        'runpy.run_path(str(PACKAGED_SCRIPT), run_name="__main__")\n'
    )
    warnings = spec_sources.script_drift_warnings(spec)
    assert len(warnings) == 1
    assert str(scripts / "pr-status.py") in warnings[0]
    assert str(packaged / "pr-status.py") in warnings[0]


def test_is_packaged_shim_requires_matching_locator_and_runner(tmp_path):
    rel = "sub/helper.py"
    locator = spec_sources._shim_locator(rel)
    marker = f'"""{spec_sources._SHIM_MARKER}."""'
    path = tmp_path / "helper.py"
    assert locator == 'PACKAGED_SCRIPT = CHECKOUT / "src" / "fabrikant" / "scripts" / "sub" / "helper.py"'
    path.write_text(f"{marker}\n{locator}\n{spec_sources._SHIM_RUNNER}\n")
    assert spec_sources._is_packaged_shim(path, rel) is True
    path.write_text(f"{marker}\n{locator}\n")
    assert spec_sources._is_packaged_shim(path, rel) is False
    path.write_text(f"{locator}\n{spec_sources._SHIM_RUNNER}\n")
    assert spec_sources._is_packaged_shim(path, rel) is False
    assert spec_sources._is_packaged_shim(tmp_path, rel) is False
    path.write_bytes(b"\xff\xfe")
    assert spec_sources._is_packaged_shim(path, rel) is False


def test_is_packaged_shim_checks_effective_code_not_comments_or_appended_lines(tmp_path):
    rel = "sub/helper.py"
    locator = spec_sources._shim_locator(rel)
    other = spec_sources._shim_locator("sub/other.py")
    marker = f'"""{spec_sources._SHIM_MARKER}."""'
    path = tmp_path / "helper.py"
    # The old locator only survives in a comment: the effective assignment points elsewhere.
    path.write_text(f"{marker}\n# {locator}\n{other}\n{spec_sources._SHIM_RUNNER}\n")
    assert spec_sources._is_packaged_shim(path, rel) is False
    # A comment containing the old locator next to the correct effective assignment is still a shim.
    path.write_text(f"{marker}\n# {other}\n{locator}\n{spec_sources._SHIM_RUNNER}\n")
    assert spec_sources._is_packaged_shim(path, rel) is True
    # An appended line of code makes it differ from both the shim and the packaged copy.
    shim = (Path(__file__).resolve().parent.parent / "scripts" / "pr-status.py").read_text()
    path.write_text(shim + '\nprint("extra")\n')
    assert spec_sources._is_packaged_shim(path, "pr-status.py") is False
    # A commented-out runpy call does not make it a shim.
    path.write_text(f"{marker}\n{locator}\n# {spec_sources._SHIM_RUNNER}\n")
    assert spec_sources._is_packaged_shim(path, rel) is False


def test_script_drift_warnings_report_undecodable_local_copy(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    local = spec.parent / "scripts" / "scan.sh"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"\xff\xfe\x00")
    warnings = spec_sources.script_drift_warnings(spec)
    assert len(warnings) == 1
    assert str(local) in warnings[0]
    assert str(packaged / "scan.sh") in warnings[0]


def test_script_drift_warnings_report_null_byte_local_copy(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    local = spec.parent / "scripts" / "scan.sh"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"\x00")
    warnings = spec_sources.script_drift_warnings(spec)
    assert len(warnings) == 1
    assert str(local) in warnings[0]
    assert str(packaged / "scan.sh") in warnings[0]


def test_script_drift_warnings_absent_when_no_scripts_or_unreadable_diff(tmp_path, monkeypatch):
    _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    assert spec_sources.script_drift_warnings(spec) == []
    scripts = spec.parent / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "scan.sh").write_text("old\n")
    assert spec_sources._content_differs(tmp_path, scripts / "scan.sh") is False


def test_packaged_script_resolution_reports_worktree_difference(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "scan.sh").write_text("old\n")
    result = spec_sources.resolve_script_references("bash scripts/scan.sh", spec, workdir=work)
    assert result.command == f"bash {packaged / 'scan.sh'}"
    assert result.rewrites[0].worktree == str(work / "scripts" / "scan.sh")
    assert result.rewrites[0].worktree_differs is True


def test_drift_warning_is_reported_by_validate_and_spec_loading(tmp_path, monkeypatch, projects_dir, capsys, caplog):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(_spec_text(tmp_path))
    scripts = projects_dir / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "scan.sh").write_text("old\n")
    monkeypatch.setattr(specs, "_logged_identity_warnings", set())
    with caplog.at_level("WARNING"):
        specs.load_projects()
    assert any("scripts/scan.sh" in rec.getMessage() for rec in caplog.records)
    with pytest.raises(SystemExit) as e:
        cli.cmd_validate(argparse.Namespace(specs=[], offline=False))
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "⚠ p:" in out and "scripts/scan.sh" in out and str(packaged / "scan.sh") in out


def test_packaged_scripts_are_not_copied_into_the_spec_snapshot(tmp_path, monkeypatch):
    from fabrikant import spec_snapshot

    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    spec.parent.mkdir(parents=True)
    data = {"name": "p", "root": str(tmp_path), **yaml.safe_load(_spec_text(tmp_path))}
    data["loops"]["l1"]["steps"].append({"type": "shell", "cmd": "bash scripts/scan.sh"})
    snapshot = spec_snapshot.build_snapshot(data)
    assert "scripts/scan.sh" not in snapshot["files"]
    assert packaged / "scan.sh" == spec_sources.shipped_script_path("scripts/scan.sh")


def test_script_drift_warnings_check_home_and_data_dirs_once_per_process(tmp_path, monkeypatch):
    packaged = _packaged(tmp_path, monkeypatch, **{"scan.sh": "new\n"})
    home, data = tmp_path / "home", tmp_path / "data"
    for root in (home, data):
        scripts = root / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "scan.sh").write_text("old\n")
    monkeypatch.setattr(config, "FABRIKANT_HOME", home)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(spec_sources, "_warned_tool_script_drift", set())
    spec = tmp_path / "proj" / "x.fabrikant.yaml"
    warnings = spec_sources.script_drift_warnings(spec)
    assert len(warnings) == 2
    assert any(str(home / "scripts" / "scan.sh") in w and str(packaged / "scan.sh") in w for w in warnings)
    assert any(str(data / "scripts" / "scan.sh") in w and str(packaged / "scan.sh") in w for w in warnings)
    assert spec_sources.script_drift_warnings(spec) == []


def test_checkout_scripts_dir_is_not_reported_as_local_drift(tmp_path, monkeypatch):
    """In a source checkout FABRIKANT_HOME/scripts is the shipped repository scripts/ directory."""
    repo = Path(__file__).resolve().parent.parent
    monkeypatch.setattr(config, "SCRIPTS_DIR", config.PACKAGE_DIR / "scripts")
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", repo)
    monkeypatch.setattr(config, "FABRIKANT_HOME", repo)
    monkeypatch.setattr(config, "DATA_DIR", repo)
    assert spec_sources.script_drift_warnings(tmp_path / "proj" / "x.fabrikant.yaml") == []


def test_unregister_target_preserves_order_and_is_path_only(tmp_path):
    first, second, third = (tmp_path / n for n in ("a", "b", "c"))
    for repo in (first, second, third):
        _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
        spec_sources.register_target(repo)
    spec_sources.unregister_target(second)
    assert spec_sources.registered_targets() == [first.resolve(), third.resolve()]
    # Deregistration does not need the repository or its spec any more.
    import shutil

    shutil.rmtree(first)
    spec_sources.unregister_target(first)
    assert spec_sources.registered_targets() == [third.resolve()]


def test_unregister_target_unknown_and_repeated(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    before = config.REGISTRY_FILE.read_text()
    with pytest.raises(ValueError, match=str(tmp_path / "other")):
        spec_sources.unregister_target(tmp_path / "other")
    assert config.REGISTRY_FILE.read_text() == before
    spec_sources.unregister_target(repo)
    after = config.REGISTRY_FILE.read_text()
    with pytest.raises(ValueError, match=str(repo.resolve())):
        spec_sources.unregister_target(repo)
    assert config.REGISTRY_FILE.read_text() == after


def test_unregister_target_write_is_atomic(tmp_path, monkeypatch):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    before = config.REGISTRY_FILE.read_text()

    def crash(self, *a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", crash)
    with pytest.raises(OSError):
        spec_sources.unregister_target(repo)
    assert config.REGISTRY_FILE.read_text() == before


def test_cli_project_remove(tmp_path, capsys):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "add", str(repo)])
    capsys.readouterr()
    cli.main(["project", "remove", str(repo)])
    out = capsys.readouterr().out
    assert "deregistriert" in out and str(repo.resolve()) in out
    assert "svc" not in specs.load_projects()
    assert spec_sources.registered_targets() == []
    with pytest.raises(SystemExit):
        cli.main(["project", "remove", str(repo)])
    assert str(repo.resolve()) in capsys.readouterr().out


def test_cli_project_remove_rejects_paused(tmp_path, capsys):
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    before = config.REGISTRY_FILE.read_text()
    for argv in (
        ["project", "remove", str(repo), "--paused"],
        ["project", "--paused", "remove", str(repo)],
    ):
        with pytest.raises(SystemExit):
            cli.main(argv)
        assert config.REGISTRY_FILE.read_text() == before
        assert pause.effective_state("svc", "l1") == "active"


def test_cli_project_remove_survives_deleted_repo_and_readd_keeps_pause(tmp_path, capsys):
    import shutil

    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "add", str(repo), "--paused"])
    capsys.readouterr()
    shutil.rmtree(repo)
    cli.main(["project", "remove", str(repo)])
    assert spec_sources.registered_targets() == []
    # Re-adding restores the registration without duplicating it and keeps pause state.
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "add", str(repo)])
    assert spec_sources.registered_targets() == [repo.resolve()]
    assert pause.effective_state("svc", "l1") == "paused"


def test_cli_project_remove_help_describes_deregistration(capsys):
    from fabrikant.i18n import t

    with pytest.raises(SystemExit) as e:
        cli.main(["project", "remove", "--help"])
    assert e.value.code == 0
    assert t("cli.help.project_remove") in capsys.readouterr().out


def test_cli_project_remove_preserves_spec_exclude_and_run_history(tmp_path, capsys):
    from helpers import put_run

    from fabrikant import pause, runs

    repo = tmp_path / "svc"
    spec = _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("# keep me\n", encoding="utf-8")
    _git(repo, "add", ".fabrikant/fabrikant.yaml")
    _git(repo, "commit", "-q", "-m", "spec")
    put_run("svc", {"id": "r1", "project": "svc", "loop": "l1", "status": "pass", "started": "2024-01-01T00:00:00Z"})
    cli.main(["project", "add", str(repo), "--paused"])
    capsys.readouterr()
    spec_before, exclude_before = spec.read_bytes(), exclude.read_bytes()
    cli.main(["project", "remove", str(repo)])
    assert spec.read_bytes() == spec_before
    assert exclude.read_bytes() == exclude_before
    assert [r["id"] for r in runs.list_runs("svc")] == ["r1"]
    # Re-adding restores discovery once with the stored run and pause state intact.
    cli.main(["project", "add", str(repo)])
    assert spec_sources.registered_targets() == [repo.resolve()]
    assert list(specs.load_projects()) == ["svc"]
    assert [r["id"] for r in runs.list_runs("svc")] == ["r1"]
    assert pause.effective_state("svc", "l1") == "paused"


def test_cli_project_add_keeps_legacy_paused_placement(tmp_path, capsys):
    from fabrikant import pause

    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    cli.main(["project", "--paused", "add", str(repo)])
    assert spec_sources.registered_targets() == [repo.resolve()]
    assert pause.effective_state("svc", "l1") == "paused"


def test_unregister_target_matches_symlink_left_at_moved_path(tmp_path):
    repo = tmp_path / "svc"
    _write(repo / ".fabrikant" / "fabrikant.yaml", LOOP)
    spec_sources.register_target(repo)
    moved = tmp_path / "moved"
    repo.rename(moved)
    repo.symlink_to(moved, target_is_directory=True)
    spec_sources.unregister_target(repo)
    assert spec_sources.registered_targets() == []
