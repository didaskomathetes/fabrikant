"""Per-step sandbox image (#163): a shell/agent step's ``image:`` names an operator-configured image.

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
from fabrikant.i18n import t as _t
from fabrikant.steps.shell import _step_shell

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


_SANDBOXED_SHELL = {"type": "shell", "cmd": "true", "sandboxed": True}
_BACKEND_AGENT = {"type": "agent", "prompt": "x", "backend": "claude_code"}
_LOCATION = "loop l1 step 0"


@pytest.fixture
def sandbox_on(monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")


@pytest.fixture
def sandbox_off(monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)


@pytest.fixture
def godot_unconfigured(monkeypatch):
    monkeypatch.delenv(_GODOT_VAR, raising=False)


@pytest.mark.parametrize("step", [_SANDBOXED_SHELL, _BACKEND_AGENT])
def test_validate_accepts_a_configured_step_image(sandbox_on, monkeypatch, tmp_path, step):
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    step = {**step, "image": "godot"}
    assert specs._validate_step_common(step, "s") == []
    assert specs._unconfigured_sandbox_images(_spec(step, tmp_path)) == []
    specs._validate_spec(_spec(step, tmp_path))
    assert specs.identity_warnings(_spec(step, tmp_path)) == []


def test_validate_rejects_an_unknown_step_image_with_the_sandbox_on(sandbox_on, godot_unconfigured, tmp_path):
    spec = _spec({**_SANDBOXED_SHELL, "image": "godot"}, tmp_path)
    with pytest.raises(ValueError, match=_GODOT_VAR) as exc:
        specs._validate_spec(spec)
    assert f"{_LOCATION}: image 'godot'" in str(exc.value)
    assert specs.identity_warnings(spec) == []


def test_unknown_step_image_with_the_sandbox_off_is_only_a_warning(sandbox_off, godot_unconfigured, tmp_path):
    spec = _spec({**_SANDBOXED_SHELL, "image": "godot"}, tmp_path)
    specs._validate_spec(spec)
    (warning,) = specs.identity_warnings(spec)
    assert warning.startswith(f"{_LOCATION}: image 'godot'") and _GODOT_VAR in warning


def test_unknown_spec_image_keeps_its_own_message(sandbox_off, godot_unconfigured, tmp_path):
    spec = _spec({"type": "shell", "cmd": "true"}, tmp_path, sandbox={"image": "godot"})
    (warning,) = specs.identity_warnings(spec)
    assert warning.startswith("sandbox.image 'godot'")


def test_image_uses_collect_spec_and_step_names_with_their_location(tmp_path):
    step = {"type": "verify", "checks": [{"type": "shell", "cmd": "true", "image": "godot"}]}
    spec = _spec(step, tmp_path, sandbox={"image": " godot "})
    spec["loops"]["l2"] = {"steps": [{"type": "agent", "image": "node"}, {"type": "shell"}]}
    spec["loops"]["l3"] = "not a mapping"
    assert specs._image_uses(spec) == [
        specs._ImageUse("godot"),
        specs._ImageUse("godot", "loop l1 step 0: verify-Check 0"),
        specs._ImageUse("node", "loop l2 step 0"),
    ]


@pytest.mark.parametrize("step", [{"type": "http", "url": "u", "image": "godot"}, {"type": "llm", "image": ""}])
def test_validate_rejects_image_on_other_step_types(step):
    (err,) = specs._validate_step_common(step, "s")
    assert err == _t("specs.step_image_wrong_step_type", where="s", types=["agent", "shell"])


@pytest.mark.parametrize("image", ["", "  ", [1], 5])
def test_validate_rejects_an_image_that_is_not_a_name(image):
    (err,) = specs._validate_step_common({**_SANDBOXED_SHELL, "image": image}, "s")
    assert err == _t("specs.step_image_not_a_name", where="s")


def test_image_on_a_host_shell_step_is_an_error_with_the_sandbox_on(sandbox_on, monkeypatch, tmp_path):
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    for sandboxed in ({}, {"sandboxed": False}):
        step = {"type": "shell", "cmd": "true", "image": "godot", **sandboxed}
        (err,) = specs._validate_step_common(step, "s")
        assert err == _t("specs.step_image_on_host", where="s")
        assert specs.identity_warnings(_spec(step, tmp_path)) == []


def test_image_on_a_host_shell_step_is_a_warning_with_the_sandbox_off(sandbox_off, monkeypatch, tmp_path):
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    step = {"type": "shell", "cmd": "true", "image": "godot"}
    assert specs._validate_step_common(step, "s") == []
    assert specs.identity_warnings(_spec(step, tmp_path)) == [_t("specs.step_image_on_host_warning", where=_LOCATION)]


@pytest.mark.parametrize("sandbox_value", ["1", ""])
def test_image_on_a_legacy_cmd_agent_step_is_only_a_warning(monkeypatch, tmp_path, sandbox_value):
    monkeypatch.setenv("FABRIKANT_SANDBOX", sandbox_value)
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    monkeypatch.delenv("FABRIKANT_AGENT_BACKEND", raising=False)
    step = {"type": "agent", "prompt": "x", "cmd": "claude -p {prompt_file}", "image": "godot"}
    assert specs._validate_step_common(step, "s") == []
    assert specs.identity_warnings(_spec(step, tmp_path)) == [
        _t("specs.step_image_legacy_agent_warning", where=_LOCATION, env_var="FABRIKANT_AGENT_BACKEND")
    ]


@pytest.mark.parametrize(
    ("extra", "env_backend"),
    [({"backend": "codex"}, ""), ({"connection": "mine"}, ""), ({}, "claude_code")],
)
def test_agent_step_with_a_backend_source_gets_no_legacy_warning(monkeypatch, extra, env_backend):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", env_backend)
    step = {"type": "agent", "prompt": "x", "cmd": "c", "image": "godot", **extra}
    assert not specs._image_may_be_ignored_by_legacy_agent(step)


def test_shell_step_on_the_host_notes_the_ignored_image(sandbox_off, tmp_path):
    lines: list[str] = []
    result = _step_shell({"worktree": str(tmp_path)}, {"type": "shell", "cmd": "true", "image": "godot"}, lines.append)
    assert result["ok"]
    assert any(_t("steps.shell.step_image_ignored_on_host", name="godot") in line for line in lines)


def test_image_on_an_agent_step_with_a_backend_is_a_warning_with_the_sandbox_off(sandbox_off, monkeypatch, tmp_path):
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    step = {"type": "agent", "prompt": "x", "backend": "codex", "image": "godot"}
    assert specs._validate_step_common(step, "s") == []
    assert specs.identity_warnings(_spec(step, tmp_path)) == [
        _t("specs.step_image_agent_sandbox_off_warning", where=_LOCATION)
    ]


def test_image_on_an_agent_step_with_a_backend_is_silent_with_the_sandbox_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(_GODOT_VAR, _GODOT_REF)
    step = {"type": "agent", "prompt": "x", "backend": "codex", "image": "godot"}
    assert specs.identity_warnings(_spec(step, tmp_path)) == []
