"""Static env checks: spec references vs. the run environment (validate, run start, run-Job pod)."""

from __future__ import annotations

import argparse
import json

import pytest

from fabrikant import cli, engine, spec_env, specs
from fabrikant.k8s import manifests
from fabrikant.k8s.job_launcher import K8sJobLauncher
from fabrikant.k8s.settings import (
    RUN_JOB_ENV_VAR,
    RUN_JOB_SECRET_ENV_VAR,
    RUN_JOB_SECRET_NAME_VAR,
    K8sSettings,
    PlainEnv,
    SecretEnvRef,
    run_job_env_names,
)
from fabrikant.runrequest import RunRequest


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _spec(steps: list[dict], *, loops: dict | None = None) -> dict:
    return {
        "name": "p",
        "root": "/tmp",
        "loops": loops or {"l": {"steps": steps}},
    }


def test_extract_required_brace_references():
    step = {
        "type": "shell",
        "cmd": 'curl -H "Authorization: Bearer ${TOKEN:?missing token}" ${API_URL} "${OPTIONAL:-x}" ${OTHER?nope}',
    }
    refs = spec_env.referenced_env(_spec([step]))
    assert [(r.name, r.where) for r in refs] == [
        ("TOKEN", "loop l step 0"),
        ("API_URL", "loop l step 0"),
        ("OTHER", "loop l step 0"),
    ]


def test_extract_ignores_single_quoted_and_escaped_references():
    step = {
        "type": "shell",
        "cmd": 'echo \'${NOT_A_VAR}\' \\${ALSO_NOT} "\\${NOR_THIS}" "${REAL}"',
    }
    assert [r.name for r in spec_env.referenced_env(_spec([step]))] == ["REAL"]


def test_extract_assignment_only_provides_after_its_command_segment():
    spec = _spec(
        [
            {"type": "shell", "cmd": 'export TOKEN="${TOKEN:?}"'},
            {"type": "shell", "cmd": "echo ${MISSING:?}; MISSING=x"},
            {"type": "shell", "cmd": "TOKEN=x; echo ${TOKEN} '${LITERAL}'"},
        ]
    )
    refs = spec_env.referenced_env(spec)
    assert [(r.name, r.where) for r in refs] == [
        ("TOKEN", "loop l step 0"),
        ("MISSING", "loop l step 1"),
    ]


def test_extract_dedupes_same_command_and_skips_assignments_and_step_env():
    step = {
        "type": "shell",
        "cmd": "LOCAL=1; export OTHER=2; echo ${LOCAL} ${OTHER} ${STEP_ENV} ${FABRIKANT_RUN_ID} ${GH_TOKEN} ${GH_TOKEN}",
        "env": {"STEP_ENV": "x"},
        "github_identity": "reviewer",
    }
    assert spec_env.referenced_env(_spec([step])) == []


@pytest.mark.parametrize(
    ("spec_extra", "expected_missing"),
    [
        ({}, {"FABRIKANT_GITLAB_TOKEN"}),
        ({"hosting": "github"}, {"FABRIKANT_GITLAB_TOKEN"}),
        ({"github": "https://github.com/org/repo.git"}, {"FABRIKANT_GITLAB_TOKEN"}),
        ({"hosting": "gitlab"}, {"GH_TOKEN", "GITHUB_TOKEN", "FABRIKANT_GH_IDENTITY"}),
        ({"github": "https://gitlab.example.com/org/repo.git"}, {"GH_TOKEN", "GITHUB_TOKEN", "FABRIKANT_GH_IDENTITY"}),
    ],
)
def test_identity_provided_token_names_depend_on_resolved_host(spec_extra, expected_missing):
    step = {
        "type": "shell",
        "cmd": "echo ${FABRIKANT_GITLAB_TOKEN} ${GH_TOKEN} ${GITHUB_TOKEN} ${FABRIKANT_GH_IDENTITY}",
        "github_identity": "dev",
    }
    spec = _spec([step]) | spec_extra
    assert {r.name for r in spec_env.referenced_env(spec)} == expected_missing


def test_gitlab_token_not_provided_without_identity_and_ambient_host_is_ignored(monkeypatch):
    monkeypatch.setenv("FABRIKANT_HOSTING", "gitlab")
    step = {"type": "shell", "cmd": "echo ${GH_TOKEN} ${FABRIKANT_GITLAB_TOKEN}", "github_identity": "dev"}
    assert {r.name for r in spec_env.referenced_env(_spec([step]))} == {"FABRIKANT_GITLAB_TOKEN"}


def test_extract_walks_verify_checks_and_pr_review_fix_checks_and_filters_loop():
    spec = _spec(
        [],
        loops={
            "one": {
                "steps": [
                    {"type": "verify", "checks": [{"type": "shell", "cmd": 'test "${CHECK_VAR}"'}]},
                    {"type": "pr_review", "model": "m", "fix_checks": ["echo ${FIX_VAR}", 42]},
                ]
            },
            "two": {"steps": [{"type": "shell", "cmd": "echo ${TWO_VAR}"}]},
        },
    )
    one = spec_env.referenced_env(spec, loop_name="one")
    assert [(r.name, r.where) for r in one] == [
        ("CHECK_VAR", "loop one step 0: verify-Check 0"),
        ("FIX_VAR", "loop one step 1: fix_check 0"),
    ]
    assert [r.name for r in spec_env.referenced_env(spec, loop_name="two")] == ["TWO_VAR"]


def test_extract_ignores_malformed_spec_shapes():
    assert spec_env.referenced_env({"loops": []}) == []
    assert spec_env.referenced_env({"loops": {"l": "bad"}}) == []
    assert spec_env.referenced_env(_spec([]), loop_name="missing") == []


def test_builtins_and_spec_env_names():
    assert spec_env.base_env_names({"PATH": "/bin", "HOME": "/h"}) == frozenset({"FABRIKANT_RUN_ID", "PATH", "HOME"})
    assert "TMPDIR" not in spec_env.base_env_names({"PATH": "/bin"})
    assert spec_env.spec_env_names(None) == set()
    assert spec_env.spec_env_names({"github_env_file": "/x"}) == {
        "FABRIKANT_ENV_FILE",
        "FABRIKANT_PROJECT_ENV_FILE",
        "FABRIKANT_COMMIT_VIA",
    }
    assert spec_env.spec_env_names({"commit_via": "api"}) == {"FABRIKANT_COMMIT_VIA"}
    assert spec_env.spec_env_names(
        {
            "protected_paths": [{"paths": ["x"], "action": "block"}],
            "hosting": "gitlab",
            "gitlab_host": "gitlab.example.com",
            "gitlab_base_url": "https://gitlab.example.com",
        }
    ) == {
        "FABRIKANT_PROTECTED_PATHS",
        "FABRIKANT_HOSTING",
        "FABRIKANT_GITLAB_HOST",
        "FABRIKANT_GITLAB_BASE_URL",
    }


def test_missing_env_references_and_message():
    spec = _spec([{"type": "shell", "cmd": "echo ${A} ${B:?} ${A}"}])
    missing = spec_env.missing_env_references(spec, ["A"])
    assert [(r.name, r.where) for r in missing] == [("B", "loop l step 0")]
    plain = spec_env.missing_env_message(missing, hint=False)
    hinted = spec_env.missing_env_message(missing)
    assert "B" in plain and "loop l step 0" in plain
    assert "dispatcher.runJobSecretKeys" in hinted
    assert spec_env.missing_env_references(spec, ["A", "B"]) == []


def test_run_env_names_include_process_and_builtins():
    names = spec_env.run_env_names({"MY_VAR": "1", "PATH": "/bin"}, {"github_env_file": "/x"})
    assert {"MY_VAR", "FABRIKANT_RUN_ID", "PATH", "FABRIKANT_ENV_FILE"} <= names
    assert "TMPDIR" not in names
    assert "FABRIKANT_ENV_FILE" not in spec_env.run_env_names({}, None)


def test_configured_run_env_names_in_k8s_mode_uses_run_job_lists_only(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LAUNCHER", "k8s-job")
    env = {
        "FABRIKANT_K8S_NAMESPACE": "ns",
        "FABRIKANT_K8S_INSTALLATION": "inst",
        "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
        "PATH": "/usr/bin",
        "HOME": "/root",
        "SERVER_ONLY_SECRET": "x",
        RUN_JOB_ENV_VAR: json.dumps([{"name": "PLAIN_VAR", "value": "1"}]),
        RUN_JOB_SECRET_ENV_VAR: json.dumps([{"name": "SECRET_VAR", "secret": "s", "key": "k"}]),
    }
    names = spec_env.configured_run_env_names(env, _spec([]))
    assert {"PLAIN_VAR", "SECRET_VAR", "PATH", "FABRIKANT_RUN_ID"} <= names
    assert "SERVER_ONLY_SECRET" not in names
    assert "TMPDIR" not in names


def test_configured_run_env_names_in_k8s_mode_forwards_agent_extras_and_falls_back_on_bad_settings(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LAUNCHER", "k8s-job")
    env = {
        "FABRIKANT_K8S_NAMESPACE": "ns",
        "FABRIKANT_K8S_INSTALLATION": "inst",
        "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
        RUN_JOB_SECRET_NAME_VAR: "ops",
        "FABRIKANT_AGENT_ENV_EXTRA": "SONAR_TOKEN",
    }
    assert {"SONAR_TOKEN", "FABRIKANT_AGENT_ENV_EXTRA"} <= spec_env.configured_run_env_names(env, _spec([]))
    bad = {"SERVER_VAR": "x"}
    assert "SERVER_VAR" in spec_env.configured_run_env_names(bad, _spec([]))


def test_run_job_env_names_mirrors_manifest():
    settings = K8sSettings(
        namespace="ns",
        installation="inst",
        run_job_image="img@sha256:1",
        run_job_env=(PlainEnv("PLAIN", "1"),),
        run_job_secret_env=(SecretEnvRef("SECRET", "s", "k"),),
        run_job_secret_name="ops",
    )
    host = {"FABRIKANT_AGENT_ENV_EXTRA": "EXTRA", "FABRIKANT_PUBLIC_URL": "https://fab.example", "UNRELATED": "x"}
    manifest = manifests.run_job(settings, RunRequest(project="p", loop="l", trigger="manual", run_id="r"), host=host)
    env_names = {item["name"] for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert run_job_env_names(settings, host) == env_names


def test_validate_warns_about_missing_env_names(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MISSING_VALIDATE_TOKEN", raising=False)
    spec = tmp_path / "envcheck.fabrikant.yaml"
    spec.write_text(
        f"name: envcheck\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'echo ${MISSING_VALIDATE_TOKEN:?}'}\n"
    )
    with pytest.raises(SystemExit) as exc:
        cli.cmd_validate(argparse.Namespace(specs=[str(spec)], offline=True))
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "⚠ envcheck:" in out and "MISSING_VALIDATE_TOKEN" in out


def test_validate_does_not_warn_when_env_is_provided(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PRESENT_VALIDATE_TOKEN", "x")
    spec = tmp_path / "envok.fabrikant.yaml"
    spec.write_text(
        f"name: envok\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'echo ${PRESENT_VALIDATE_TOKEN}'}\n"
    )
    with pytest.raises(SystemExit) as exc:
        cli.cmd_validate(argparse.Namespace(specs=[str(spec)], offline=True))
    assert exc.value.code == 0
    assert "PRESENT_VALIDATE_TOKEN" not in capsys.readouterr().out


class _FakeCluster:
    def __init__(self) -> None:
        self.created: list[dict] = []

    def create_job(self, manifest):
        self.created.append(manifest)
        return {"metadata": {"resourceVersion": "1"}}


def _job_settings(**kw) -> K8sSettings:
    return K8sSettings(namespace="ns", installation="inst", run_job_image="img@sha256:1", **kw)


def test_dispatcher_refuses_run_job_with_missing_spec_env_before_creating_it(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "envp.fabrikant.yaml").write_text(
        f"name: envp\nroot: {root}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'curl -H \"$AUTH\" ${RUN_JOB_MISSING:?}'}\n"
    )
    fake = _FakeCluster()
    launcher = K8sJobLauncher(_job_settings(), fake)
    with pytest.raises(spec_env.MissingEnvError, match="RUN_JOB_MISSING"):
        launcher.start(RunRequest(project="envp", loop="l", trigger="manual", run_id="r-miss"))
    assert fake.created == []


def test_dispatcher_accepts_run_job_with_configured_secret_env(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "envp.fabrikant.yaml").write_text(
        f"name: envp\nroot: {root}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'echo ${RUN_JOB_MISSING}'}\n"
    )
    fake = _FakeCluster()
    launcher = K8sJobLauncher(_job_settings(run_job_secret_env=(SecretEnvRef("RUN_JOB_MISSING", "s", "k"),)), fake)
    launcher.start(RunRequest(project="envp", loop="l", trigger="manual", run_id="r-ok"))
    assert len(fake.created) == 1


def test_dispatcher_skips_env_check_for_unknown_or_broken_project(projects_dir):
    fake = _FakeCluster()
    launcher = K8sJobLauncher(_job_settings(), fake)
    launcher.start(RunRequest(project="unknown", loop="l", trigger="manual", run_id="r-u"))
    assert len(fake.created) == 1


def test_dispatcher_does_not_check_current_spec_for_resume(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "envp.fabrikant.yaml").write_text(
        f"name: envp\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: 'echo ${{NEW_SECRET}}'}}\n"
    )
    fake = _FakeCluster()
    launcher = K8sJobLauncher(_job_settings(), fake)
    request = RunRequest(project="envp", loop="l", trigger="manual", run_id="r-resume", resume_id="r-resume")
    launcher.start(request)
    assert len(fake.created) == 1


def test_dispatcher_accepts_engine_injected_spec_env(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "envp.fabrikant.yaml").write_text(
        f"name: envp\nroot: {root}\nprotected_paths:\n  - {{paths: [x], action: block}}\n"
        "loops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'echo ${FABRIKANT_PROTECTED_PATHS}'}\n"
    )
    fake = _FakeCluster()
    launcher = K8sJobLauncher(_job_settings(), fake)
    launcher.start(RunRequest(project="envp", loop="l", trigger="manual", run_id="r-env"))
    assert len(fake.created) == 1


def test_inprocess_run_fails_at_setup_when_spec_env_is_missing(projects_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("INPROCESS_MISSING", raising=False)
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "inproc.fabrikant.yaml").write_text(
        f"name: inproc\nroot: {root}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'echo ${INPROCESS_MISSING:?}'}\n"
    )
    with pytest.raises(Exception, match="INPROCESS_MISSING"):
        engine.run_loop("inproc", "l", trigger="manual")


def test_spec_validation_does_not_reject_missing_runtime_env(tmp_path):
    spec = _spec([{"type": "shell", "cmd": "echo ${ONLY_AT_RUN_TIME}"}])
    spec["root"] = str(tmp_path)
    specs._validate_spec(spec)
