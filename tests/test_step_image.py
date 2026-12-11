"""Per-step sandbox image (#164): a shell/agent step's ``image:`` names an operator-configured image.

Same allowlist as the spec's ``sandbox.image`` (``FABRIKANT_SANDBOX_IMAGE_<NAME>``); the step's name takes
precedence for that step's executions and is resolved before any runtime sees it.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from fabrikant import engine, sandbox, specs
from fabrikant.hosting import spec_context

_SCHEMA = json.loads((Path(sandbox.__file__).parent / "fabrikant-spec.schema.json").read_text(encoding="utf-8"))
_GODOT_VAR = "FABRIKANT_SANDBOX_IMAGE_GODOT"
_GODOT_REF = "registry.local/godot@sha256:abc"
_ENV = {_GODOT_VAR: _GODOT_REF, "FABRIKANT_SANDBOX_IMAGE_NODE": "registry.local/node@sha256:def"}


def _spec(step: dict, tmp_path, **extra) -> dict:
    return {"name": "p", "root": str(tmp_path), "loops": {"l1": {"steps": [step]}}, **extra}


@pytest.mark.parametrize(
    ("step", "expected"),
    [({"image": " godot "}, "godot"), ({}, ""), ({"image": 5}, ""), ({"image": ["x"]}, "")],
)
def test_step_image_name(step, expected):
    assert sandbox.step_image_name(step) == expected


def test_for_run_uses_the_step_image_over_the_spec_image():
    with spec_context({"sandbox": {"image": "node", "memory": "8g"}}), sandbox.step_image_context({"image": "godot"}):
        cfg = sandbox.SandboxConfig.for_run(env=_ENV)
    assert (cfg.image, cfg.memory) == (_GODOT_REF, "8g")


def test_for_run_without_a_step_image_keeps_the_spec_image_and_unbinds():
    with spec_context({"sandbox": {"image": "node"}}):
        with sandbox.step_image_context({"image": "godot"}):
            pass
        with sandbox.step_image_context({"type": "shell"}):
            assert sandbox.SandboxConfig.for_run(env=_ENV).image == "registry.local/node@sha256:def"
        assert sandbox.SandboxConfig.for_run(env=_ENV).image == "registry.local/node@sha256:def"


def test_for_run_fails_closed_on_an_unconfigured_step_image():
    with sandbox.step_image_context({"image": "godot"}), pytest.raises(ValueError, match=_GODOT_VAR):
        sandbox.SandboxConfig.for_run(env={})


def test_dispatch_binds_the_step_image_for_builtin_handlers(monkeypatch):
    seen = []
    monkeypatch.setattr(
        engine, "_builtin_handlers", lambda: {"shell": lambda *_: seen.append(sandbox._step_image.get())}
    )
    engine._dispatch_step({}, {"type": "shell", "cmd": "true", "image": "godot"}, print)
    assert seen == ["godot"]
    assert sandbox._step_image.get() == ""


def test_schema_step_image_accepts_names_only():
    prop = _SCHEMA["$defs"]["step"]["properties"]["image"]
    assert prop["x-types"] == ["shell", "agent"]
    jsonschema.validate("godot", prop)
    for reference in ("registry.local/img:tag", "img@sha256:abc", "Godot", "with_underscore"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(reference, prop)


@pytest.mark.parametrize("step_type", ["shell", "agent"])
def test_validate_accepts_a_configured_step_image(monkeypatch, tmp_path, step_type):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    step = {"type": step_type, "image": "godot", "cmd": "true", "prompt": "x"}
    assert specs._validate_step_common(step, "s") == []
    assert specs._unconfigured_sandbox_images(_spec(step, tmp_path)) == []


def test_validate_rejects_an_unknown_step_image_with_the_sandbox_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.delenv(_GODOT_VAR, raising=False)
    spec = _spec({"type": "shell", "cmd": "true", "image": "godot"}, tmp_path)
    with pytest.raises(ValueError, match=_GODOT_VAR):
        specs._validate_spec(spec)
    assert specs.identity_warnings(spec) == []


def test_unknown_step_image_with_the_sandbox_off_is_only_a_warning(monkeypatch, tmp_path):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.delenv(_GODOT_VAR, raising=False)
    spec = _spec({"type": "shell", "cmd": "true", "image": "godot"}, tmp_path)
    specs._validate_spec(spec)
    (warning,) = specs.identity_warnings(spec)
    assert "godot" in warning and _GODOT_VAR in warning


def test_image_names_collects_spec_and_step_names_once(tmp_path):
    step = {"type": "verify", "checks": [{"type": "shell", "cmd": "true", "image": "godot"}]}
    spec = _spec(step, tmp_path, sandbox={"image": "godot"})
    spec["loops"]["l2"] = {"steps": [{"type": "agent", "image": "node"}, {"type": "shell"}]}
    spec["loops"]["l3"] = "not a mapping"
    assert specs._image_names(spec) == ["godot", "node"]


@pytest.mark.parametrize(
    "step",
    [{"type": "http", "url": "u", "image": "godot"}, {"type": "shell", "image": ""}, {"type": "shell", "image": [1]}],
)
def test_validate_rejects_image_on_other_types_or_non_names(step):
    (err,) = specs._validate_step_common(step, "s")
    assert err.startswith("s: ") and "shell" in err
