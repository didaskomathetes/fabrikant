"""Spec package layout: public surface re-exports, compatibility aliases and patch seams.

Covers the ``fabrikant.specs`` package re-exporting the former ``specs.py`` API, the six legacy
top-level modules resolving to the same module objects as their ``fabrikant.specs.*`` counterparts
(so attribute rebinding through either path reaches the live code), that rebinding is undone when a
patch context ends, the fixed order of validation error messages, and the packaged schema resource.
"""

import ast
import importlib
import sys

import pytest

import fabrikant
from fabrikant import config, spec_expand, spec_proposals, spec_snapshot, spec_sources, spec_yaml, specs, specschema
from fabrikant.specs import core, expand, proposals, schema, snapshot, sources, validation, yaml

ALIASES = (
    ("spec_expand", expand),
    ("spec_snapshot", snapshot),
    ("spec_sources", sources),
    ("spec_proposals", proposals),
    ("specschema", schema),
    ("spec_yaml", yaml),
)


def _defined(module) -> set[str]:
    source = (config.PACKAGE_DIR / "specs" / f"{module.__name__.rsplit('.', 1)[1]}.py").read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_public_surface_reexports_core_names():
    for name in _defined(core):
        assert getattr(specs, name) is getattr(core, name), name


def test_validation_names_are_reexported():
    for name in _defined(validation):
        assert getattr(core, name) is getattr(validation, name), name
        assert getattr(specs, name) is getattr(validation, name), name


@pytest.mark.parametrize("module", [specs, core])
@pytest.mark.parametrize("name", ["origin_url", "step_registry", "access_profiles", "_logged_identity_warnings"])
def test_rebinding_reaches_validation(module, name, monkeypatch):
    marker = object()
    monkeypatch.setattr(module, name, marker)
    assert getattr(validation, name) is marker


@pytest.mark.parametrize("module", [specs, core])
@pytest.mark.parametrize("name", ["origin_url", "step_registry", "access_profiles", "_logged_identity_warnings"])
def test_rebinding_is_restored_when_validation_patch_ends(module, name, monkeypatch):
    """Leaving the patch context restores the original object in validation, core and the package."""
    original = getattr(validation, name)
    marker = object()
    with monkeypatch.context() as patch:
        patch.setattr(module, name, marker)
        assert getattr(validation, name) is marker
        assert getattr(core, name) is marker
        if module is specs:
            assert getattr(specs, name) is marker
    assert getattr(validation, name) is original
    assert getattr(core, name) is original
    assert getattr(specs, name) is original


@pytest.mark.parametrize("module", [specs, core, validation])
def test_validation_error_message_order_is_stable(module):
    """Metadata, trigger, loop option and step errors are reported in that fixed order."""
    missing_root = "/nonexistent/split-spec-validation-root"
    spec = {
        "name": "p",
        "root": missing_root,
        "loops": {
            "l1": {
                "triggers": [{"type": "on_issue"}],  # no repo (trigger error)
                "exclusive_group": " ",  # empty loop option
                "steps": [{"type": "agent", "prompt": "x", "sandboxed": True}],  # sandboxed agent
            }
        },
    }
    with pytest.raises(ValueError) as exc:
        module._validate_spec(spec)
    assert str(exc.value).split("\n  ") == [
        "Spec ungültig:",
        f"root fehlt oder existiert nicht: {missing_root!r}",
        "loop l1 trigger 0: on_issue ohne repo (Trigger- oder Spec-Ebene)",
        "loop l1: exclusive_group darf nicht leer sein (ist ' ')",
        "loop l1 step 0: sandboxed gilt nur für shell-Steps und muss true/false sein",
    ]


@pytest.mark.parametrize(("alias_name", "target"), ALIASES)
def test_compatibility_aliases_are_same_module_objects(alias_name, target):
    alias = importlib.import_module(f"fabrikant.{alias_name}")
    assert alias is target
    assert getattr(fabrikant, alias_name) is target


@pytest.mark.parametrize(
    ("alias_name", "attr"),
    [
        ("spec_expand", "substitute"),
        ("spec_snapshot", "MAX_FILE_BYTES"),
        ("spec_sources", "_write_registry"),
        ("spec_proposals", "_archive"),
        ("specschema", "SCHEMA_PATH"),
        ("spec_yaml", "load_yaml"),
    ],
)
def test_alias_attribute_rebinding_reaches_live_module(alias_name, attr, monkeypatch):
    alias = importlib.import_module(f"fabrikant.{alias_name}")
    target = dict(ALIASES)[alias_name]

    def marker():
        return None

    monkeypatch.setattr(alias, attr, marker)
    assert getattr(target, attr) is marker
    monkeypatch.setattr(target, attr, marker)
    assert getattr(alias, attr) is marker


@pytest.mark.parametrize("alias_name", [name for name, _ in ALIASES])
def test_top_level_files_are_alias_shims_only(alias_name):
    source = (config.PACKAGE_DIR / f"{alias_name}.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def test_specs_package_rebinding_reaches_core(monkeypatch):
    def fake_origin(root, *, push=False):
        return "https://example.invalid/x.git"

    monkeypatch.setattr(specs, "origin_url", fake_origin)
    assert core.origin_url is fake_origin
    assert specs.origin_url is fake_origin


def test_specs_package_forwards_dynamic_core_attributes(monkeypatch):
    marker = set()
    monkeypatch.setattr(specs, "_logged_identity_warnings", marker)
    assert core._logged_identity_warnings is marker
    assert specs._logged_identity_warnings is marker


def test_specs_package_new_attribute_stays_on_package(monkeypatch):
    monkeypatch.setattr(specs, "_split_test_only", 42, raising=False)
    assert specs._split_test_only == 42
    assert not hasattr(core, "_split_test_only")


def test_specs_package_unknown_attribute_raises():
    name = "_does_not_exist_split_test"
    with pytest.raises(AttributeError):
        getattr(specs, name)


def test_specs_package_without_core_raises_attribute_error(monkeypatch):
    monkeypatch.delitem(sys.modules, "fabrikant.specs.core")
    name = "_does_not_exist_split_test"
    with pytest.raises(AttributeError):
        getattr(specs, name)
    monkeypatch.setitem(sys.modules, "fabrikant.specs.core", core)


def test_specs_package_rebinding_without_core_stays_on_package(monkeypatch):
    monkeypatch.delitem(sys.modules, "fabrikant.specs.core")
    monkeypatch.setattr(specs, "_split_test_without_core", 7, raising=False)
    assert specs._split_test_without_core == 7
    monkeypatch.setitem(sys.modules, "fabrikant.specs.core", core)


def test_spec_schema_resource_path_is_packaged():
    assert schema.SCHEMA_PATH.is_file()
    assert schema.SCHEMA_PATH.parent == config.PACKAGE_DIR
    assert schema.load_schema()["$id"].endswith("fabrikant-spec.schema.json")


def test_moved_modules_import_from_inside_specs_package():
    assert spec_expand.expand_spec is expand.expand_spec
    assert spec_snapshot.build_snapshot is snapshot.build_snapshot
    assert spec_sources.resolve_relative is sources.resolve_relative
    assert spec_proposals.migrate_pending is proposals.migrate_pending
    assert specschema.validate_spec is schema.validate_spec
    assert spec_yaml.load_yaml is yaml.load_yaml
