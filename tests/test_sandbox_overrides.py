"""Per-spec sandbox overrides (image/resources): the typed `sandbox:` spec block and `SandboxConfig.for_run`.

`image` is an operator-configured image NAME (#163, ADR 0054 amendment 2026-12-09): the deployment
maps names to references (`FABRIKANT_SANDBOX_IMAGE_<NAME>`); specs never carry raw references.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from fabrikant import sandbox, specs
from fabrikant.hosting import spec_context

_SCHEMA = json.loads((Path(sandbox.__file__).parent / "fabrikant-spec.schema.json").read_text(encoding="utf-8"))


def test_overrides_from_spec_missing_or_invalid_yields_defaults():
    assert sandbox.SandboxOverrides.from_spec(None) == sandbox.SandboxOverrides()
    assert sandbox.SandboxOverrides.from_spec({}) == sandbox.SandboxOverrides()
    assert sandbox.SandboxOverrides.from_spec({"sandbox": "not-a-mapping"}) == sandbox.SandboxOverrides()


def test_overrides_from_spec_reads_only_known_fields():
    ov = sandbox.SandboxOverrides.from_spec({"sandbox": {"image": "godot", "extra": "ignored"}})
    assert (ov.image, ov.memory, ov.cpus) == ("godot", "", "")
    assert (ov.cpu_request, ov.memory_request) == ("", "")


def test_overrides_from_spec_reads_requests():
    ov = sandbox.SandboxOverrides.from_spec({"sandbox": {"cpu_request": "2", "memory_request": "2Gi"}})
    assert (ov.cpu_request, ov.memory_request) == ("2", "2Gi")


def test_overrides_apply_keeps_unset_fields():
    base = sandbox.SandboxConfig(image="base", memory="4g", cpus="2")
    out = sandbox.SandboxOverrides(image="", memory="", cpus="4").apply(base)
    assert (out.image, out.memory, out.cpus) == ("base", "4g", "4")


def test_overrides_apply_requests():
    base = sandbox.SandboxConfig(image="base", memory="4g", cpus="2")
    out = sandbox.SandboxOverrides(cpu_request="2", memory_request="2Gi").apply(base)
    assert (out.cpu_request, out.memory_request) == ("2", "2Gi")
    assert (out.memory, out.cpus) == ("4g", "2")


def test_apply_resolves_the_image_name_against_the_deployment_config():
    base = sandbox.SandboxConfig(image="base", memory="4g", cpus="2")
    env = {"FABRIKANT_SANDBOX_IMAGE_GODOT": "registry.local/godot@sha256:abc"}
    out = sandbox.SandboxOverrides(image="godot", memory="8g", cpus="").apply(base, env)
    assert (out.image, out.memory, out.cpus) == ("registry.local/godot@sha256:abc", "8g", "2")


def test_apply_maps_dashed_names_to_underscore_env_vars():
    env = {"FABRIKANT_SANDBOX_IMAGE_GLG_DEV": "ref:1"}
    assert sandbox.image_reference_for("glg-dev", env) == "ref:1"
    assert sandbox.image_name_env_var("glg.dev") == "FABRIKANT_SANDBOX_IMAGE_GLG_DEV"


def test_apply_raises_on_a_name_the_deployment_does_not_configure():
    base = sandbox.SandboxConfig(image="base")
    with pytest.raises(ValueError, match="godot"):
        sandbox.SandboxOverrides(image="godot").apply(base, {})
    # Fail-closed: never silently fall back to the default image.
    with pytest.raises(ValueError):
        sandbox.SandboxOverrides(image="godot").apply(base)


def test_for_run_without_a_run_spec_equals_env():
    assert sandbox.SandboxConfig.for_run().image == sandbox.SandboxConfig.from_env().image


def test_for_run_resolves_the_bound_run_spec_image_name():
    spec = {"sandbox": {"image": "godot", "memory": "8g", "cpus": "4"}}
    env = {"FABRIKANT_SANDBOX_IMAGE_GODOT": "registry.local/godot@sha256:abc"}
    with spec_context(spec):
        cfg = sandbox.SandboxConfig.for_run(env=env)
    assert (cfg.image, cfg.memory, cfg.cpus) == ("registry.local/godot@sha256:abc", "8g", "4")


def test_schema_exposes_the_sandbox_block():
    assert _SCHEMA["properties"]["sandbox"] == {"$ref": "#/$defs/sandbox"}
    block = _SCHEMA["$defs"]["sandbox"]
    assert block["additionalProperties"] is False
    assert set(block["properties"]) == {"image", "memory", "cpus", "cpu_request", "memory_request"}
    assert all(value["type"] == "string" for value in block["properties"].values())


def test_schema_image_accepts_names_and_rejects_references():
    block = _SCHEMA["$defs"]["sandbox"]["properties"]["image"]
    jsonschema.validate("godot", block)
    jsonschema.validate("glg-dev-2", block)
    for reference in ("registry.local/img:tag", "img@sha256:abc", "Godot", "9godot", "with_underscore"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(reference, block)


def test_schema_rejects_bad_sandbox_subkeys():
    block = _SCHEMA["$defs"]["sandbox"]
    jsonschema.validate({"image": "x", "memory": "8g", "cpus": "4"}, block)
    jsonschema.validate({}, block)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"imag": "x"}, block)  # unknown subkey
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"image": 5}, block)  # non-string


def _spec_with_sandbox(sandbox_block: dict, tmp_path) -> dict:
    """Minimal otherwise-valid spec carrying a `sandbox:` block (`root` is always required)."""
    return {
        "name": "p",
        "root": str(tmp_path),
        "loops": {"l1": {"steps": [{"type": "shell", "cmd": "echo hi"}]}},
        "sandbox": sandbox_block,
    }


def test_validate_rejects_an_unknown_image_name_with_the_sandbox_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.delenv("FABRIKANT_SANDBOX_IMAGE_GODOT", raising=False)
    spec = _spec_with_sandbox({"image": "godot"}, tmp_path)
    with pytest.raises(ValueError) as exc:
        specs._validate_spec(spec)
    assert "godot" in str(exc.value)
    assert "FABRIKANT_SANDBOX_IMAGE_GODOT" in str(exc.value)
    assert specs.identity_warnings(spec) == []  # an error, not also a warning


def test_unknown_image_name_with_the_sandbox_off_is_only_a_warning(monkeypatch, tmp_path):
    """Validated without the deployment's env (developer machine, target repo CI) or with the sandbox off,
    the name is never used: the spec stays valid and the warning names the missing variable."""
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.delenv("FABRIKANT_SANDBOX_IMAGE_GODOT", raising=False)
    spec = _spec_with_sandbox({"image": "godot"}, tmp_path)
    specs._validate_spec(spec)
    (warning,) = specs.identity_warnings(spec)
    assert "godot" in warning and "FABRIKANT_SANDBOX_IMAGE_GODOT" in warning


@pytest.mark.parametrize("sandbox_on", ["1", ""])
def test_validate_accepts_a_configured_image_name(monkeypatch, tmp_path, sandbox_on):
    monkeypatch.setenv("FABRIKANT_SANDBOX", sandbox_on)
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "registry.local/godot@sha256:abc")
    spec = _spec_with_sandbox({"image": "godot"}, tmp_path)
    specs._validate_spec(spec)
    assert specs.identity_warnings(spec) == []


def test_validate_ignores_sandbox_without_image(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.delenv("FABRIKANT_SANDBOX_IMAGE_GODOT", raising=False)
    spec = _spec_with_sandbox({"memory": "2g"}, tmp_path)
    specs._validate_spec(spec)
    assert specs.identity_warnings(spec) == []


_REQUEST_KEYS = {"cpu_request", "memory_request"}


@pytest.mark.parametrize(
    ("key", "value"),
    [("cpu_request", v) for v in ("", "2", "0.5", "500m")]
    + [("memory_request", v) for v in ("", "2g", "2GB", "512Mi", "1073741824")],
)
def test_schema_accepts_request_quantities(key, value):
    jsonschema.validate({key: value}, _SCHEMA["$defs"]["sandbox"])


@pytest.mark.parametrize(
    ("key", "value"),
    [("cpu_request", v) for v in (2, "two", "2 cores", "-1", "0.5m", "2g")]
    + [("memory_request", v) for v in (2, "lots", "2 Gi", "-1g", "1.5g", "500m5")],
)
def test_validate_rejects_malformed_requests(tmp_path, key, value):
    with pytest.raises(ValueError, match=key):
        specs._validate_spec(_spec_with_sandbox({key: value}, tmp_path))


@pytest.mark.parametrize(
    ("block", "refused"),
    [
        ({"cpu_request": "2", "cpus": "2"}, set()),
        ({"cpu_request": "2000m", "cpus": "2"}, set()),
        ({"cpu_request": "2001m", "cpus": "2"}, {"cpu_request"}),
        ({"cpu_request": "1", "cpus": "0.5"}, {"cpu_request"}),
        ({"memory_request": "4Gi", "memory": "4g"}, set()),
        ({"memory_request": "5g", "memory": "4096m"}, {"memory_request"}),
        ({"memory_request": "8Gi", "cpu_request": "8", "memory": "4g", "cpus": "4"}, _REQUEST_KEYS),
        ({"memory_request": "8Gi", "cpu_request": "8"}, set()),  # no limit known without the deployment
    ],
)
def test_validate_refuses_a_request_above_the_specs_own_limit(tmp_path, block, refused):
    _assert_refused(_spec_with_sandbox(block, tmp_path), refused)


@pytest.mark.parametrize(
    ("block", "refused"),
    [
        # Decimal SI (uppercase bare suffix, 1000-based) vs binary limit: 500M = 500,000,000 B
        # fits a 477Mi limit (500,170,752 B) and exceeds a 400Mi limit.
        ({"memory_request": "500M", "memory": "477Mi"}, set()),
        ({"memory_request": "500M", "memory": "400Mi"}, {"memory_request"}),
        # Docker-style lowercase bare suffix stays binary: 2g == 2Gi.
        ({"memory_request": "2g", "memory": "2Gi"}, set()),
        ({"memory_request": "2g", "memory": "1Gi"}, {"memory_request"}),
    ],
)
def test_validate_memory_request_parses_decimal_si_separately(monkeypatch, tmp_path, block, refused):
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "128Mi")
    _assert_refused(_spec_with_sandbox(block, tmp_path), refused)


@pytest.mark.parametrize(
    ("block", "refused"),
    [
        # A resource override without a request reserves the override itself, so low limits are
        # accepted; an explicit request still has to fit below the limit.
        ({"cpus": "50m"}, set()),
        ({"memory": "64Mi"}, set()),
        ({"cpus": "50m", "cpu_request": "100m"}, {"cpu_request"}),
        ({"memory": "64Mi", "memory_request": "128Mi"}, {"memory_request"}),
        ({"cpus": "100m"}, set()),
        ({"memory": "128Mi"}, set()),
    ],
)
def test_validate_refuses_a_request_above_the_limit_on_kubernetes(monkeypatch, tmp_path, block, refused):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "kubernetes")
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "64Mi")
    _assert_refused(_spec_with_sandbox(block, tmp_path), refused)


def test_validate_ignores_the_default_request_off_kubernetes(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "32Mi")
    _assert_refused(_spec_with_sandbox({"cpus": "50m", "memory": "64Mi"}, tmp_path), set())


@pytest.mark.parametrize(("runtime", "refused"), [("kubernetes", _REQUEST_KEYS), ("docker", set())])
def test_validate_compares_requests_with_the_deployment_limit_on_kubernetes_only(
    monkeypatch, tmp_path, runtime, refused
):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", runtime)
    spec = _spec_with_sandbox({"memory_request": "5g", "cpu_request": "3"}, tmp_path)
    _assert_refused(spec, refused)  # default limits: 4g, 2 CPUs
    monkeypatch.setenv("FABRIKANT_SANDBOX_MEMORY", "8g")
    monkeypatch.setenv("FABRIKANT_SANDBOX_CPUS", "4")
    _assert_refused(spec, set())


def _assert_refused(spec: dict, keys: set[str]) -> None:
    """Validation refuses exactly the requests ``keys`` for being above their limit."""
    if not keys:
        specs._validate_spec(spec)
        return
    with pytest.raises(ValueError) as exc:
        specs._validate_spec(spec)
    assert {key for key in _REQUEST_KEYS if f"sandbox.{key} '" in str(exc.value)} == keys


@pytest.mark.parametrize(
    ("key", "value"),
    [("memory", v) for v in ("lots", "-1g", "2 Gi", "1.5g", "4g!")]
    + [("cpus", v) for v in ("two", "-1", "2 cores", "0.5m", "2g")],
)
def test_schema_rejects_malformed_limits(key, value):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({key: value}, _SCHEMA["$defs"]["sandbox"])


@pytest.mark.parametrize(
    ("key", "value"),
    [("memory", v) for v in ("", "8g", "512m", "2Gi", "1073741824")] + [("cpus", v) for v in ("", "2", "0.5", "500m")],
)
def test_schema_accepts_valid_limits(key, value):
    jsonschema.validate({key: value}, _SCHEMA["$defs"]["sandbox"])


@pytest.mark.parametrize(
    ("key", "value"),
    [("memory", "lots"), ("memory", "1.5g"), ("cpus", "two"), ("cpus", "0.5m")],
)
def test_from_spec_rejects_malformed_limits(key, value):
    with pytest.raises(ValueError, match=key):
        sandbox.SandboxOverrides.from_spec({"sandbox": {key: value}})


def test_from_spec_accepts_valid_limits():
    ov = sandbox.SandboxOverrides.from_spec({"sandbox": {"memory": "8g", "cpus": "0.5"}})
    assert (ov.memory, ov.cpus) == ("8g", "0.5")


def test_from_spec_rejects_memory_below_work_size_at_validate_and_apply(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="1g"):
        specs._validate_spec(_spec_with_sandbox({"memory": "1g"}, tmp_path))
    with pytest.raises(ValueError, match="1g"):
        sandbox.SandboxOverrides(memory="1g").apply(sandbox.SandboxConfig(memory="4g", work_size="2g"))
    # A smaller deployment work_size allows it; equal is enough.
    sandbox.SandboxOverrides(memory="1g").apply(sandbox.SandboxConfig(memory="4g", work_size="1g"))
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "512m")
    specs._validate_spec(_spec_with_sandbox({"memory": "1g"}, tmp_path))


def test_memory_size_parser_handles_binary_and_decimal_units():
    from decimal import Decimal

    from fabrikant.sandbox_config import _memory_size_bytes

    assert _memory_size_bytes("1024") == Decimal(1024)
    assert _memory_size_bytes("2g") == Decimal(2 * 1024**3)
    assert _memory_size_bytes("2Gi") == Decimal(2 * 1024**3)
    assert _memory_size_bytes("500M") == Decimal(500 * 1000**2)
    assert _memory_size_bytes("2GB") == Decimal(2 * 1024**3)
    assert _memory_size_bytes("bad") is None


def test_apply_ignores_malformed_work_size_for_the_memory_check():
    # Deployment work_size is operator config; a malformed value skips the comparison rather than crashing.
    out = sandbox.SandboxOverrides(memory="1g").apply(sandbox.SandboxConfig(memory="4g", work_size="bad"))
    assert out.memory == "1g"


def test_apply_defaults_requests_to_overridden_limits_only():
    base = sandbox.SandboxConfig(memory="4g", cpus="2")
    out = sandbox.SandboxOverrides(memory="8g", cpus="4").apply(base)
    assert (out.memory_request, out.cpu_request) == ("8g", "4")
    # An explicit request keeps winning; an untouched field keeps the manifest default.
    explicit = sandbox.SandboxOverrides(memory="8g", memory_request="2Gi").apply(base)
    assert (explicit.memory_request, explicit.cpu_request) == ("2Gi", "")
    untouched = sandbox.SandboxOverrides().apply(base)
    assert (untouched.memory_request, untouched.cpu_request) == ("", "")


def test_apply_does_not_reject_deployment_memory_below_work_size():
    out = sandbox.SandboxOverrides().apply(sandbox.SandboxConfig(memory="1g", work_size="2g"))
    assert out.memory == "1g"


def test_validate_rejects_overrides_above_machine_capacity(monkeypatch, tmp_path):
    from decimal import Decimal

    from fabrikant.capacity import MachineCapacity

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr(
        "fabrikant.specs.validation.runtime_machine_capacity",
        lambda: MachineCapacity(memory_bytes=Decimal(2 * 1024**3), cpus=Decimal(2)),
    )
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "128Mi")
    with pytest.raises(ValueError, match="sandbox.memory '4g'"):
        specs._validate_spec(_spec_with_sandbox({"memory": "4g"}, tmp_path))
    with pytest.raises(ValueError, match="sandbox.cpus '4'"):
        specs._validate_spec(_spec_with_sandbox({"cpus": "4"}, tmp_path))
    specs._validate_spec(_spec_with_sandbox({"memory": "2g", "cpus": "2"}, tmp_path))


def test_validate_skips_machine_capacity_when_unknown(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr("fabrikant.specs.validation.runtime_machine_capacity", lambda: None)
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "128Mi")
    specs._validate_spec(_spec_with_sandbox({"memory": "9999g", "cpus": "999"}, tmp_path))


def test_validate_skips_machine_capacity_with_sandbox_off(monkeypatch, tmp_path):
    from decimal import Decimal

    from fabrikant.capacity import MachineCapacity

    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.setattr(
        "fabrikant.specs.validation.runtime_machine_capacity",
        lambda: MachineCapacity(memory_bytes=Decimal(1), cpus=Decimal(0)),
    )
    monkeypatch.setenv("FABRIKANT_SANDBOX_WORK_SIZE", "128Mi")
    specs._validate_spec(_spec_with_sandbox({"memory": "9999g", "cpus": "999"}, tmp_path))


def test_validate_does_not_query_machine_capacity_without_resource_overrides(monkeypatch, tmp_path):
    def fail() -> None:
        raise AssertionError("unexpected capacity query")

    monkeypatch.setattr("fabrikant.specs.validation.runtime_machine_capacity", fail)
    specs._validate_spec(_spec_with_sandbox({"image": "x"}, tmp_path))


def test_exchange_start_applies_bound_spec_to_docker_command_and_normalizes_cpus(monkeypatch, tmp_path):
    from pathlib import Path

    from fabrikant.execution import exchange
    from fabrikant.execution.docker import DockerRuntime
    from fabrikant.execution.port import ExecutionRequest

    cwd = tmp_path / "work"
    cwd.mkdir()
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/x", session_id="s")
    monkeypatch.setattr(sandbox, "prepare_exchange", lambda *a, **k: ex)
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "registry.local/godot@sha256:abc")
    spec = {"sandbox": {"image": "godot", "memory": "8g", "cpus": "500m"}}
    with spec_context(spec):
        execution = exchange.start(DockerRuntime(), ExecutionRequest(session_id="s", cmd=("agent",), workdir=str(cwd)))
    argv = execution.argv
    assert argv[argv.index("--memory") + 1] == "8g"
    assert argv[argv.index("--cpus") + 1] == "0.5"  # Docker rejects Kubernetes's "500m"
    assert "registry.local/godot@sha256:abc" in argv


def test_docker_command_normalizes_milli_cpu_values_to_cores():
    from pathlib import Path

    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/x", session_id="s")
    for value, expected in (("500m", "0.5"), ("1500m", "1.5"), ("1000m", "1"), ("2", "2"), ("0.5", "0.5")):
        argv = sandbox.render_docker_cmd(sandbox.SandboxConfig(cpus=value), "s", ["true"], ex, {})
        assert argv[argv.index("--cpus") + 1] == expected
