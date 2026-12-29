"""Kubernetes run Job manifest (ADR 0075 stage 3, #646): golden, round trip, no secret values."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fabrikant import cli
from fabrikant.k8s import manifests
from fabrikant.k8s.request import dispatch_label, job_name, run_label
from fabrikant.k8s.settings import (
    RUN_JOB_AFFINITY_VAR,
    RUN_JOB_CA_VAR,
    RUN_JOB_ENV_VAR,
    RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR,
    RUN_JOB_EXTRA_VOLUMES_VAR,
    RUN_JOB_NAMESPACE_VAR,
    RUN_JOB_SECRET_ENV_VAR,
    RUN_JOB_SECRET_NAME_VAR,
    RUN_JOB_VOLUME_VAR,
    CaCertRef,
    K8sSettings,
    PlainEnv,
    RunJobVolume,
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
    manifest = manifests.run_job(_settings(), _request(), host={})
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert manifest == expected


def test_run_job_carries_the_public_ui_url_for_notification_links():
    host = {"FABRIKANT_PUBLIC_URL": " https://fab.example/ ", "UNRELATED": "x"}
    manifest = manifests.run_job(_settings(), _request(), host=host)
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item.get("value") for item in container["env"]}
    assert env["FABRIKANT_PUBLIC_URL"] == "https://fab.example/"
    assert "UNRELATED" not in env


def test_request_round_trips_through_the_manifest():
    request = _request(initial_vars={"body": "line 1\nline 2", "n": 3}, note="n", actor="ann", held_scope="p::l")
    manifest = manifests.run_job(_settings(), request, host={})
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
    manifest = manifests.run_job(_settings(), _request(), host={})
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
    secret_env = [item for item in container["env"] if "valueFrom" in item]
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


def test_run_job_forwards_agent_env_extras_as_secret_refs():
    """The run Job pod carries the variables FABRIKANT_AGENT_ENV_EXTRA names (and the list
    itself) as secretKeyRefs to the deployment's secret — never as values."""
    host = {
        "FABRIKANT_AGENT_ENV_EXTRA": "SONAR_TOKEN, HTTP_PROXY,FABRIKANT_DB_URL,",
        "SONAR_TOKEN": "secret-value",
        "HTTP_PROXY": "http://proxy",
    }
    settings = _settings(run_job_secret_name="ops-secrets")
    manifest = manifests.run_job(settings, _request(), host=host)
    env = manifest["spec"]["template"]["spec"]["containers"][0]["env"]
    secret_env = {item["name"]: item["valueFrom"]["secretKeyRef"] for item in env if "valueFrom" in item}
    assert secret_env["FABRIKANT_AGENT_ENV_EXTRA"] == {"name": "ops-secrets", "key": "FABRIKANT_AGENT_ENV_EXTRA"}
    assert secret_env["SONAR_TOKEN"] == {"name": "ops-secrets", "key": "SONAR_TOKEN"}
    assert secret_env["HTTP_PROXY"] == {"name": "ops-secrets", "key": "HTTP_PROXY"}
    # An explicit reference wins and is not duplicated; no extra value reaches the manifest.
    assert secret_env["FABRIKANT_DB_URL"] == {"name": "db-secret", "key": "url"}
    assert secret_env["GITHUB_TOKEN"] == {"name": "hosting-secret", "key": "token"}
    assert len([i for i in env if i["name"] == "FABRIKANT_AGENT_ENV_EXTRA"]) == 1
    assert all(item.get("value") not in ("secret-value", "http://proxy") for item in env)
    assert "FABRIKANT_AGENT_ENV_EXTRA" not in {item["name"] for item in env if "value" in item}


def test_run_job_without_secret_name_does_not_forward_extras():
    """Without a configured secret there is no Secret to reference; values never enter the pod."""
    host = {"FABRIKANT_AGENT_ENV_EXTRA": "SONAR_TOKEN", "SONAR_TOKEN": "secret-value"}
    manifest = manifests.run_job(_settings(), _request(), host=host)
    names = {item["name"] for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "SONAR_TOKEN" not in names and "FABRIKANT_AGENT_ENV_EXTRA" not in names


def test_run_job_agent_extras_never_override_the_run_request_env():
    host = {"FABRIKANT_AGENT_ENV_EXTRA": "FABRIKANT_RUN_REQUEST,SONAR_TOKEN", "FABRIKANT_RUN_REQUEST": "x"}
    settings = _settings(run_job_secret_name="ops-secrets")
    manifest = manifests.run_job(settings, _request(), host=host)
    env = manifest["spec"]["template"]["spec"]["containers"][0]["env"]
    assert [i for i in env if i["name"] == RUN_REQUEST_ENV][0]["value"].startswith("{")
    assert not any("valueFrom" in i and i["name"] == RUN_REQUEST_ENV for i in env)
    assert any("valueFrom" in i and i["name"] == "SONAR_TOKEN" for i in env)


def test_run_job_forwards_no_extras_when_the_list_is_empty():
    host = {"FABRIKANT_AGENT_ENV_EXTRA": " , ", "SONAR_TOKEN": "secret-value"}
    settings = _settings(run_job_secret_name="ops-secrets")
    manifest = manifests.run_job(settings, _request(), host=host)
    names = {item["name"] for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "SONAR_TOKEN" not in names and "FABRIKANT_AGENT_ENV_EXTRA" not in names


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
    manifest = manifests.run_job(settings, _request(run_id="r"), host={})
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
            RUN_JOB_SECRET_NAME_VAR: "ops-secrets",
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
    assert settings.run_job_secret_name == "ops-secrets"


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


def test_settings_read_the_run_jobs_namespace_env_and_ca():
    settings = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "steps",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            "FABRIKANT_K8S_RUN_JOB_NAMESPACE": "run-ns",
            RUN_JOB_ENV_VAR: json.dumps([{"name": "PGSSLMODE", "value": "verify-full"}]),
            RUN_JOB_CA_VAR: json.dumps({"secret": "db-ca", "key": "ca.crt"}),
            RUN_JOB_VOLUME_VAR: json.dumps({"claim": " fabrikant-data ", "mountPath": " /data "}),
        }
    )
    assert settings.run_jobs_namespace == "run-ns"
    assert settings.run_job_env == (PlainEnv("PGSSLMODE", "verify-full"),)
    assert settings.run_job_ca == CaCertRef("db-ca", "ca.crt")
    assert settings.run_job_volume == RunJobVolume("fabrikant-data", "/data")
    # Empty settings: the run Jobs live in the client's namespace, no plain env, no CA or data mount.
    plain = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "steps",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
        }
    )
    assert plain.run_jobs_namespace == "steps"
    assert plain.run_job_env == () and plain.run_job_ca is None and plain.run_job_volume is None


@pytest.mark.parametrize("value", ["run ns", "run_ns", "-run", "run-"])
def test_invalid_run_jobs_namespace_is_refused(value):
    with pytest.raises(SettingsError, match=RUN_JOB_NAMESPACE_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_NAMESPACE_VAR: value,
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '[{"name": "PGSSLMODE", "value": 1}]',
        '[{"name": "", "value": "x"}]',
        '[{"name": "PGSSLMODE"}]',
        '[{"name": "FABRIKANT_RUN_REQUEST", "value": "x"}]',
        '[{"name": "A", "value": "x"}, {"name": "A", "value": "y"}]',
    ],
)
def test_invalid_run_job_env_is_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_ENV_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_ENV_VAR: raw,
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"secret": "db-ca"}',
        '{"secret": "db-ca", "key": "ca.crt", "path": "/x"}',
        '{"secret": "", "key": "ca.crt"}',
        '{"secret": "db-ca", "key": 1}',
    ],
)
def test_invalid_run_job_ca_is_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_CA_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_CA_VAR: raw,
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"claim": "fabrikant-data"}',
        '{"claim": "fabrikant-data", "mountPath": "/data", "extra": "x"}',
        '{"claim": "", "mountPath": "/data"}',
        '{"claim": "  ", "mountPath": "/data"}',
        '{"claim": 1, "mountPath": "/data"}',
        '{"claim": "fabrikant-data", "mountPath": "data"}',
        '{"claim": "fabrikant-data", "mountPath": "/"}',
        '{"claim": "fabrikant-data", "mountPath": "/data/../etc"}',
        '{"claim": "fabrikant-data", "mountPath": 1}',
    ],
)
def test_invalid_run_job_volume_is_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_VOLUME_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_VOLUME_VAR: raw,
            }
        )


def test_extra_volume_and_mount_settings_render_into_the_run_job_manifest():
    volumes = [{"name": "github-app-key", "secret": {"secretName": "github-app-key"}}]
    mounts = [{"name": "github-app-key", "mountPath": "/etc/fabrikant/github-app", "readOnly": True}]
    settings = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "ns",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            "FABRIKANT_K8S_RUN_JOB_IMAGE": "img@sha256:1",
            RUN_JOB_EXTRA_VOLUMES_VAR: json.dumps(volumes),
            RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR: json.dumps(mounts),
        }
    )
    assert settings.run_job_extra_volumes == tuple(volumes)
    assert settings.run_job_extra_volume_mounts == tuple(mounts)
    manifest = manifests.run_job(settings, _request(run_id="r"), host={})
    pod = manifest["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert pod["volumes"] == volumes
    assert container["volumeMounts"] == mounts
    # Empty settings add nothing to the manifest.
    plain = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "ns",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            "FABRIKANT_K8S_RUN_JOB_IMAGE": "img@sha256:1",
        }
    )
    assert plain.run_job_extra_volumes == () and plain.run_job_extra_volume_mounts == ()
    plain_manifest = manifests.run_job(plain, _request(run_id="r"), host={})
    assert "volumes" not in plain_manifest["spec"]["template"]["spec"]
    assert "volumeMounts" not in plain_manifest["spec"]["template"]["spec"]["containers"][0]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        "[1]",
        '[{"secret": {"secretName": "s"}}]',
        '[{"name": ""}]',
        '[{"name": " padded "}]',
        '[{"name": "data"}]',
        '[{"name": "db-ca"}]',
        '[{"name": "a"}, {"name": "a"}]',
    ],
)
def test_invalid_extra_volumes_are_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_EXTRA_VOLUMES_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_EXTRA_VOLUMES_VAR: raw,
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        "[1]",
        '[{"mountPath": "/etc/key"}]',
        '[{"name": "key"}]',
        '[{"name": "key", "mountPath": "etc/key"}]',
        '[{"name": "key", "mountPath": "/"}]',
        '[{"name": "key", "mountPath": "/etc/../key"}]',
        '[{"name": "key", "mountPath": "/etc/key", "readOnly": "yes"}]',
        '[{"name": "other", "mountPath": "/etc/key"}]',
        '[{"name": "data", "mountPath": "/data"}]',
        '[{"name": "db-ca", "mountPath": "/etc/fabrikant/db-ca"}]',
    ],
)
def test_invalid_extra_volume_mounts_are_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_EXTRA_VOLUMES_VAR: json.dumps([{"name": "key", "secret": {"secretName": "s"}}]),
                RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR: raw,
            }
        )


@pytest.mark.parametrize(
    ("extra_env", "name"),
    [
        ({RUN_JOB_VOLUME_VAR: json.dumps({"claim": "data", "mountPath": "/data"})}, "data"),
        ({RUN_JOB_CA_VAR: json.dumps({"secret": "db", "key": "ca.crt"})}, "db-ca"),
    ],
)
def test_extra_volume_mount_may_mount_the_reserved_volumes_present_in_the_run_job_pod(extra_env, name):
    mounts = [{"name": name, "mountPath": f"/mnt/{name}", "readOnly": True}]
    settings = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "ns",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR: json.dumps(mounts),
            **extra_env,
        }
    )
    assert settings.run_job_extra_volume_mounts == tuple(mounts)


def test_manifest_carries_the_client_and_sandbox_environment_of_the_server():
    """The orchestrator starts the run's executions like the server does: it needs the client's variables
    (cluster access, the FABRIKANT_K8S_* settings) and the sandbox selection — not the host's other env."""
    host = {
        "HOME": "/data",
        "PATH": "/usr/bin",
        "FABRIKANT_K8S_NAMESPACE": "steps",
        "FABRIKANT_K8S_INSTALLATION": "inst",
        "FABRIKANT_SANDBOX": "1",
        "FABRIKANT_SANDBOX_RUNTIME": "kubernetes",
        "FABRIKANT_SANDBOX_IMAGE": "agent@sha256:1",
        "FABRIKANT_SANDBOX_IMAGE_GODOT": "godot@sha256:2",
        "FABRIKANT_SANDBOX_MEMORY": "6g",
        "FABRIKANT_SANDBOX_CPUS": "4",
        "FABRIKANT_SANDBOX_PIDS_LIMIT": "1024",
        "FABRIKANT_SANDBOX_USER": "10001:10001",
        "FABRIKANT_SANDBOX_WORK_SIZE": "3g",
        "FABRIKANT_SANDBOX_TMP_SIZE": "4g",
        "FABRIKANT_SANDBOX_NETWORK": "docker-only",
        "FABRIKANT_STEP_PROGRESS_INTERVAL": "2.5",
        "FABRIKANT_GIT_PUSH_MAX_CHARS": "500000",
        "FABRIKANT_EXECUTION_ENV_TOKEN": "step-only",
        "UNRELATED": "x",
    }
    settings = _settings(
        run_job_env=(PlainEnv("PGSSLMODE", "verify-full"),),
        run_job_namespace="run-ns",
    )
    manifest = manifests.run_job(settings, _request(), host=host)
    env = {item["name"]: item.get("value") for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["FABRIKANT_K8S_NAMESPACE"] == "steps"
    assert env["FABRIKANT_SANDBOX_RUNTIME"] == "kubernetes"
    assert env["FABRIKANT_SANDBOX_IMAGE_GODOT"] == "godot@sha256:2"
    assert env["PGSSLMODE"] == "verify-full"  # the configured plain env reaches the pod too
    # The execution limits travel too: without them the orchestrator's pods get the sandbox defaults (#828).
    for name in ("MEMORY", "CPUS", "PIDS_LIMIT", "USER", "WORK_SIZE", "TMP_SIZE"):
        assert env[f"FABRIKANT_SANDBOX_{name}"] == host[f"FABRIKANT_SANDBOX_{name}"]
    assert env["FABRIKANT_STEP_PROGRESS_INTERVAL"] == "2.5"  # sampling runs in the run Job pod too
    assert env["FABRIKANT_GIT_PUSH_MAX_CHARS"] == "500000"  # git_push validates against the server's cap too
    assert "UNRELATED" not in env and "FABRIKANT_EXECUTION_ENV_TOKEN" not in env
    assert "FABRIKANT_SANDBOX_NETWORK" not in env  # a Docker setting, meaningless to the Kubernetes runtime


def test_blank_sandbox_settings_stay_out_of_the_manifest():
    """A blank value is no setting: the orchestrator falls back to the default like the server does."""
    manifest = manifests.run_job(_settings(), _request(), host={"FABRIKANT_SANDBOX_TMP_SIZE": "  "})
    names = {item["name"] for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "FABRIKANT_SANDBOX_TMP_SIZE" not in names


def test_manifest_mounts_the_database_ca_certificate_read_only():
    settings = _settings(run_job_ca=CaCertRef("db-ca", "server-ca.pem"))
    manifest = manifests.run_job(settings, _request(), host={})
    spec = manifest["spec"]["template"]["spec"]
    container = spec["containers"][0]
    assert container["volumeMounts"] == [
        {"name": manifests.RUN_JOB_CA_VOLUME, "mountPath": manifests.RUN_JOB_CA_DIR, "readOnly": True}
    ]
    assert spec["volumes"] == [
        {
            "name": manifests.RUN_JOB_CA_VOLUME,
            "secret": {"secretName": "db-ca", "items": [{"key": "server-ca.pem", "path": "ca.crt"}]},
        }
    ]
    # Without a CA: no volumes and no mounts (the system's trusted CAs apply).
    plain = manifests.run_job(_settings(), _request(), host={})
    assert "volumes" not in plain["spec"]["template"]["spec"]
    assert "volumeMounts" not in plain["spec"]["template"]["spec"]["containers"][0]


def test_manifest_mounts_the_data_claim_alongside_the_database_ca():
    settings = _settings(
        run_job_volume=RunJobVolume("fabrikant-data", "/data"),
        run_job_ca=CaCertRef("db-ca", "ca.crt"),
    )
    manifest = manifests.run_job(settings, _request(), host={})
    spec = manifest["spec"]["template"]["spec"]
    container = spec["containers"][0]
    assert container["volumeMounts"] == [
        {"name": manifests.RUN_JOB_DATA_VOLUME, "mountPath": "/data"},
        {"name": manifests.RUN_JOB_CA_VOLUME, "mountPath": manifests.RUN_JOB_CA_DIR, "readOnly": True},
    ]
    assert spec["volumes"] == [
        {"name": manifests.RUN_JOB_DATA_VOLUME, "persistentVolumeClaim": {"claimName": "fabrikant-data"}},
        {
            "name": manifests.RUN_JOB_CA_VOLUME,
            "secret": {"secretName": "db-ca", "items": [{"key": "ca.crt", "path": "ca.crt"}]},
        },
    ]


def test_settings_read_the_run_job_affinity_and_empty_means_none():
    settings = K8sSettings.from_env(
        {
            "FABRIKANT_K8S_NAMESPACE": "ns",
            "FABRIKANT_K8S_INSTALLATION": "inst",
            "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
            RUN_JOB_AFFINITY_VAR: json.dumps({"app.kubernetes.io/name": "fabrikant", "tier": "server"}),
        }
    )
    assert settings.run_job_affinity == (("app.kubernetes.io/name", "fabrikant"), ("tier", "server"))
    for raw in ("", "  ", "{}"):
        plain = K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_AFFINITY_VAR: raw,
            }
        )
        assert plain.run_job_affinity == ()


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '"fabrikant"',
        '{"app": 1}',
        '{"app": null}',
        '{"": "fabrikant"}',
        '{"app": ""}',
    ],
)
def test_invalid_run_job_affinity_is_refused(raw):
    with pytest.raises(SettingsError, match=RUN_JOB_AFFINITY_VAR):
        K8sSettings.from_env(
            {
                "FABRIKANT_K8S_NAMESPACE": "ns",
                "FABRIKANT_K8S_INSTALLATION": "inst",
                "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
                RUN_JOB_AFFINITY_VAR: raw,
            }
        )


def test_manifest_carries_a_required_pod_affinity_to_the_server_node():
    labels = (("app.kubernetes.io/name", "fabrikant"), ("app.kubernetes.io/instance", "inst"))
    manifest = manifests.run_job(_settings(run_job_affinity=labels), _request(), host={})
    spec = manifest["spec"]["template"]["spec"]
    assert spec["affinity"] == {
        "podAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {"matchLabels": dict(labels)},
                    "topologyKey": manifests.RUN_JOB_AFFINITY_TOPOLOGY_KEY,
                }
            ]
        }
    }
    assert manifests.RUN_JOB_AFFINITY_TOPOLOGY_KEY == "kubernetes.io/hostname"
    # The existing stable run Job labels stay on the pod template.
    assert manifest["spec"]["template"]["metadata"]["labels"] == {
        manifests.LABEL_INSTALLATION: "inst",
        manifests.LABEL_COMPONENT: manifests.RUN_JOB_COMPONENT,
        manifests.LABEL_RUN_ID: "2026-12-18-l",
    }
    plain = manifests.run_job(_settings(), _request(), host={})
    assert "affinity" not in plain["spec"]["template"]["spec"]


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
