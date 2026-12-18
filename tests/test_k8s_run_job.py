"""Kubernetes run Job manifest (ADR 0075 stage 3, #646): golden, round trip, no secret values."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fabrikant import cli
from fabrikant.k8s import manifests
from fabrikant.k8s.request import dispatch_label, job_name, run_label
from fabrikant.k8s.settings import (
    RUN_JOB_SECRET_ENV_VAR,
    K8sSettings,
    SecretEnvRef,
    SettingsError,
)
from fabrikant.runrequest import RUN_REQUEST_ENV, RunRequest

GOLDEN = Path(__file__).parent / "golden" / "run_job_manifest.json"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _request(**overrides) -> RunRequest:
    data = {
        "project": "p",
        "loop": "l",
        "trigger": "manual",
        "run_id": "2026-12-18-l",
        "initial_vars": {"issue": 7},
        "attempt": 1,
        "retry_of": "r0",
    }
    data.update(overrides)
    return RunRequest(**data)


def _settings(**overrides) -> K8sSettings:
    data = {
        "namespace": "ns",
        "installation": "inst",
        "run_job_image": "ghcr.io/didaskomathetes/fabrikant@sha256:abc",
        "run_job_service_account": "fabrikant-orchestrator",
        "run_job_ttl_seconds": 3600,
        "run_job_cpu_request": "250m",
        "run_job_memory_request": "512Mi",
        "run_job_cpu_limit": "2",
        "run_job_memory_limit": "2Gi",
        "run_job_image_pull_secrets": ("registry-pull",),
        "run_job_secret_env": (
            SecretEnvRef("FABRIKANT_DB_URL", "db-secret", "url"),
            SecretEnvRef("GITHUB_TOKEN", "hosting-secret", "token"),
        ),
    }
    data.update(overrides)
    return K8sSettings(**data)


def test_golden_run_job_manifest():
    manifest = manifests.run_job(_settings(), _request())
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert manifest == expected


def test_request_round_trips_through_the_manifest():
    request = _request(initial_vars={"body": "line 1\nline 2", "n": 3}, note="n", actor="ann", held_scope="p::l")
    manifest = manifests.run_job(_settings(), request)
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    entry = next(item for item in container["env"] if item["name"] == RUN_REQUEST_ENV)
    assert RunRequest.from_json(entry["value"]) == request


def test_request_dollar_references_survive_kubelet_env_expansion():
    request = _request(initial_vars={"body": "cost $(HOME) and $$"}, note="$(PWD)", actor="$(USER)")
    manifest = manifests.run_job(_settings(), request)
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    entry = next(item for item in container["env"] if item["name"] == RUN_REQUEST_ENV)
    assert entry["value"] == request.to_json().replace("$", "$$")
    # The kubelet turns every `$$` back into a literal `$` and expands nothing inside the JSON.
    unescaped = entry["value"].replace("$$", "$")
    assert RunRequest.from_json(unescaped) == request


def test_manifest_strips_an_in_process_lease_token_and_marks_the_record_claimed():
    request = _request(lease_token="dispatcher-lease")
    manifest = manifests.run_job(_settings(), request)
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    raw = next(item["value"] for item in container["env"] if item["name"] == RUN_REQUEST_ENV)
    assert "lease_token" not in raw
    parsed = RunRequest.from_json(raw.replace("$$", "$"))
    assert parsed.lease_token == ""
    assert parsed.record_claimed is True


def test_manifest_has_references_not_secret_values_and_one_retry():
    manifest = manifests.run_job(_settings(), _request())
    assert manifest["spec"]["backoffLimit"] == 0
    assert manifest["spec"]["ttlSecondsAfterFinished"] == 3600
    spec = manifest["spec"]["template"]["spec"]
    assert spec["serviceAccountName"] == "fabrikant-orchestrator"
    assert spec["restartPolicy"] == "Never"
    assert spec["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    container = spec["containers"][0]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    assert container["image"] == "ghcr.io/didaskomathetes/fabrikant@sha256:abc"
    assert container["command"] == ["fabrikant"]
    assert container["args"] == ["run-job"]
    secret_env = [item for item in container["env"] if item["name"] != RUN_REQUEST_ENV]
    assert secret_env == [
        {
            "name": "FABRIKANT_DB_URL",
            "valueFrom": {"secretKeyRef": {"name": "db-secret", "key": "url"}},
        },
        {
            "name": "GITHUB_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": "hosting-secret", "key": "token"}},
        },
    ]
    assert all("value" not in item for item in secret_env)
    assert spec["imagePullSecrets"] == [{"name": "registry-pull"}]


def test_manifest_omits_optional_sections_and_uses_configured_defaults():
    settings = K8sSettings(
        namespace="ns",
        installation="inst",
        run_job_image="img@sha256:1",
        run_job_cpu_request="",
        run_job_memory_request="",
        run_job_cpu_limit="",
        run_job_memory_limit="",
    )
    manifest = manifests.run_job(settings, _request(run_id="r"))
    spec = manifest["spec"]["template"]["spec"]
    container = spec["containers"][0]
    assert container["resources"] == {}
    assert "imagePullSecrets" not in spec
    assert manifest["metadata"]["labels"] == {
        manifests.LABEL_INSTALLATION: "inst",
        manifests.LABEL_COMPONENT: manifests.RUN_JOB_COMPONENT,
        manifests.LABEL_RUN_ID: "r",
    }
    assert container["env"] == [{"name": RUN_REQUEST_ENV, "value": _request(run_id="r").to_json()}]


def test_run_job_requires_a_configured_image():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_RUN_JOB_IMAGE"):
        manifests.run_job(K8sSettings(namespace="ns", installation="inst"), _request())


def test_run_ids_become_safe_labels_and_dns_names():
    assert run_label("r1") == "r1"
    assert run_label("x" * 64).startswith("run-")
    assert len(run_label("x" * 64)) == 20
    assert job_name("My Run/1") == "fabrikant-run-my-run-1-e30f353067"
    assert job_name("!!!").startswith("fabrikant-run-")
    assert len(job_name("a" * 100)) <= 63
    assert dispatch_label("d1") == "d1"
    assert dispatch_label("!" * 64).startswith("dispatch-")
    assert len(dispatch_label("!" * 64)) <= 63
    assert job_name("r1", "d1") != job_name("r1")
    assert run_label("r1") == "r1"


def test_resume_job_does_not_collide_with_the_original_job_or_another_resume():
    original = _request(run_id="2026-12-18-l")
    first_resume = _request(run_id="2026-12-18-l", resume_id="2026-12-18-l", dispatch_id="d1")
    second_resume = _request(run_id="2026-12-18-l", resume_id="2026-12-18-l", dispatch_id="d2")
    first = manifests.run_job(_settings(), original)
    again = manifests.run_job(_settings(), first_resume)
    twice = manifests.run_job(_settings(), second_resume)
    assert len({first["metadata"]["name"], again["metadata"]["name"], twice["metadata"]["name"]}) == 3
    # Every Job of the run stays selectable by run id; the dispatch token has its own label.
    assert first["metadata"]["labels"][manifests.LABEL_RUN_ID] == "2026-12-18-l"
    assert again["metadata"]["labels"][manifests.LABEL_RUN_ID] == "2026-12-18-l"
    assert twice["metadata"]["labels"][manifests.LABEL_RUN_ID] == "2026-12-18-l"
    assert manifests.LABEL_RUN_DISPATCH not in first["metadata"]["labels"]
    assert again["metadata"]["labels"][manifests.LABEL_RUN_DISPATCH] == "d1"
    assert twice["metadata"]["labels"][manifests.LABEL_RUN_DISPATCH] == "d2"
    assert first["spec"]["template"]["metadata"]["labels"] == first["metadata"]["labels"]
    assert again["spec"]["template"]["metadata"]["labels"] == again["metadata"]["labels"]
    assert twice["spec"]["template"]["metadata"]["labels"] == twice["metadata"]["labels"]


def test_settings_read_and_validate_run_job_configuration():
    settings = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "ns",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            "FABRIKANT_K8S_RUN_JOB_IMAGE": "img@sha256:1",
            "FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT": "sa",
            "FABRIKANT_K8S_RUN_JOB_TTL_SECONDS": "0",
            "FABRIKANT_K8S_RUN_JOB_CPU_REQUEST": "1",
            "FABRIKANT_K8S_RUN_JOB_MEMORY_REQUEST": "1Gi",
            "FABRIKANT_K8S_RUN_JOB_CPU_LIMIT": "2",
            "FABRIKANT_K8S_RUN_JOB_MEMORY_LIMIT": "2Gi",
            "FABRIKANT_K8S_RUN_JOB_IMAGE_PULL_SECRETS": "a, b",
            RUN_JOB_SECRET_ENV_VAR: json.dumps([{"name": "TOKEN", "secret": "s", "key": "k"}]),
        }
    )
    assert settings.run_job_image == "img@sha256:1"
    assert settings.run_job_service_account == "sa"
    assert settings.run_job_ttl_seconds == 0
    assert (
        settings.run_job_cpu_request,
        settings.run_job_memory_request,
        settings.run_job_cpu_limit,
        settings.run_job_memory_limit,
    ) == ("1", "1Gi", "2", "2Gi")
    assert settings.run_job_image_pull_secrets == ("a", "b")
    assert settings.run_job_secret_env == (SecretEnvRef("TOKEN", "s", "k"),)


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '[{"name": "TOKEN", "secret": "s"}]',
        '[{"name": "", "secret": "s", "key": "k"}]',
        '[{"name": "TOKEN", "secret": 1, "key": "k"}]',
        '[{"name": "FABRIKANT_RUN_REQUEST", "secret": "s", "key": "k"}]',
        '[{"name": "TOKEN", "secret": "s", "key": "k"}, {"name": "TOKEN", "secret": "s", "key": "other"}]',
    ],
)
def test_invalid_secret_env_references_are_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_SECRET_ENV_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_SECRET_ENV_VAR: raw,
            }
        )


def test_invalid_run_job_ttl_is_refused():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_RUN_JOB_TTL_SECONDS"):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                "FABRIKANT_K8S_RUN_JOB_TTL_SECONDS": "-1",
            }
        )


def test_run_job_cli_reads_the_request_from_the_environment(monkeypatch, capsys):
    request = _request()
    seen: list[RunRequest] = []
    monkeypatch.setenv(RUN_REQUEST_ENV, request.to_json())
    monkeypatch.setattr(
        cli,
        "run_request",
        lambda parsed: seen.append(parsed) or {"id": "2026-12-18-l", "project": "p", "loop": "l", "status": "pass"},
    )
    cli.cmd_run_job(None)
    assert seen == [request]
    assert "PASS  p/l  (2026-12-18-l)" in capsys.readouterr().out


def test_run_job_cli_reports_missing_or_invalid_requests(monkeypatch, capsys):
    monkeypatch.delenv(RUN_REQUEST_ENV, raising=False)
    with pytest.raises(SystemExit) as missing:
        cli.cmd_run_job(None)
    assert missing.value.code == 1
    assert RUN_REQUEST_ENV in capsys.readouterr().out
    monkeypatch.setenv(RUN_REQUEST_ENV, "not json")
    with pytest.raises(SystemExit) as invalid:
        cli.cmd_run_job(None)
    assert invalid.value.code == 1
    assert "invalid run request" in capsys.readouterr().out


def test_run_job_cli_reports_run_failure(monkeypatch, capsys):
    monkeypatch.setenv(RUN_REQUEST_ENV, _request().to_json())

    def fail(_request):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "run_request", fail)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_run_job(None)
    assert exc.value.code == 1
    assert "boom" in capsys.readouterr().out
