"""Per-spec sandbox overrides (image/resources): the typed `sandbox:` spec block and `SandboxConfig.for_run`."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from fabrikant import sandbox
from fabrikant.hosting import spec_context

_SCHEMA = json.loads((Path(sandbox.__file__).parent / "fabrikant-spec.schema.json").read_text(encoding="utf-8"))


def test_overrides_from_spec_missing_or_invalid_yields_defaults():
    assert sandbox.SandboxOverrides.from_spec(None) == sandbox.SandboxOverrides()
    assert sandbox.SandboxOverrides.from_spec({}) == sandbox.SandboxOverrides()
    assert sandbox.SandboxOverrides.from_spec({"sandbox": "not-a-mapping"}) == sandbox.SandboxOverrides()


def test_overrides_from_spec_reads_only_known_fields():
    ov = sandbox.SandboxOverrides.from_spec({"sandbox": {"image": "img:1", "extra": "ignored"}})
    assert (ov.image, ov.memory, ov.cpus) == ("img:1", "", "")


def test_overrides_apply_keeps_unset_fields():
    base = sandbox.SandboxConfig(image="base", memory="4g", cpus="2")
    out = sandbox.SandboxOverrides(image="img", memory="", cpus="4").apply(base)
    assert (out.image, out.memory, out.cpus) == ("img", "4g", "4")


def test_for_run_without_a_run_spec_equals_env():
    assert sandbox.SandboxConfig.for_run().image == sandbox.SandboxConfig.from_env().image


def test_for_run_applies_the_bound_run_spec():
    spec = {"sandbox": {"image": "godot:1", "memory": "8g", "cpus": "4"}}
    with spec_context(spec):
        cfg = sandbox.SandboxConfig.for_run()
    assert (cfg.image, cfg.memory, cfg.cpus) == ("godot:1", "8g", "4")


def test_schema_exposes_the_sandbox_block():
    assert _SCHEMA["properties"]["sandbox"] == {"$ref": "#/$defs/sandbox"}
    block = _SCHEMA["$defs"]["sandbox"]
    assert block["additionalProperties"] is False
    assert set(block["properties"]) == {"image", "memory", "cpus"}
    assert all(value["type"] == "string" for value in block["properties"].values())


def test_schema_rejects_bad_sandbox_subkeys():
    block = _SCHEMA["$defs"]["sandbox"]
    jsonschema.validate({"image": "x", "memory": "8g", "cpus": "4"}, block)
    jsonschema.validate({}, block)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"imag": "x"}, block)  # unknown subkey
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"image": 5}, block)  # non-string
