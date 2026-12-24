"""Strict YAML loading: duplicate mapping keys are rejected, naming key + both lines.

Acceptance of the duplicate-key fix: a duplicate loop name, a duplicate step key
and a duplicate top-level key each fail validation; a valid spec loads unchanged;
all bundled templates and the example spec still load."""

import pytest
import yaml

from fabrikant import config, spec_expand, spec_yaml, specs, templates


def _spec_file(tmp_path, text: str):
    """Write `text` as a project spec file and return its path."""
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _english_messages(monkeypatch):
    """The suite default is German (conftest autouse); these tests assert the EN message shape."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")


# ---------------------------------------------------------------- load_yaml (unit)
def test_load_yaml_valid_unchanged():
    text = "a: 1\nb:\n  - x\n  - y\nc: {d: true}\n"
    assert spec_yaml.load_yaml(text) == {"a": 1, "b": ["x", "y"], "c": {"d": True}}


def test_duplicate_key_names_key_and_both_lines():
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        spec_yaml.load_yaml("name: p\nroot: .\nname: q\n")
    msg = str(exc.value)
    assert "'name'" in msg
    assert "line 1" in msg  # first occurrence
    assert "line 3" in msg  # repeated occurrence


def test_duplicate_key_error_is_a_value_error():
    assert issubclass(spec_yaml.DuplicateKeyError, ValueError)


def test_duplicate_key_error_in_german(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        spec_yaml.load_yaml("a: 1\na: 2\n")
    assert "Doppelter YAML-Schlüssel" in str(exc.value)


def test_nested_duplicate_key_rejected():
    with pytest.raises(spec_yaml.DuplicateKeyError, match="'x'"):
        spec_yaml.load_yaml("outer:\n  x: 1\n  x: 2\n")


def test_merge_key_override_allowed():
    """A merge override is not a duplicate key: ``<<: *b`` plus an explicit key the anchor also
    defines is legitimate YAML — the explicit value wins, exactly as with ``yaml.safe_load``."""
    text = "base: &b\n  x: 1\nmerged:\n  <<: *b\n  x: 2\n"
    assert spec_yaml.load_yaml(text)["merged"] == {"x": 2}


def test_merge_key_list_overlap_earlier_source_wins():
    """``<<: [*a, *b]`` with overlapping keys: the earlier source wins, as ``SafeConstructor`` does."""
    text = "a: &a\n  x: 1\n  y: 1\nb: &b\n  x: 2\nmerged:\n  <<: [*a, *b]\n"
    assert spec_yaml.load_yaml(text)["merged"] == {"x": 1, "y": 1}


def test_duplicate_inside_merge_source_rejected():
    """A repeated key inside the anchored mapping is still a real duplicate — merging must not
    smuggle it in."""
    text = "base: &b\n  x: 1\n  x: 2\nmerged:\n  <<: *b\n"
    with pytest.raises(spec_yaml.DuplicateKeyError, match="'x'"):
        spec_yaml.load_yaml(text)


def test_unhashable_key_raises_yaml_error():
    """A complex key (``? [a, b]``) fails with PyYAML's ``ConstructorError`` — a ``yaml.YAMLError`` —
    not a bare ``TypeError``, so callers catching ``yaml.YAMLError`` (e.g. the template params
    endpoint) keep working."""
    with pytest.raises(yaml.YAMLError) as exc:
        spec_yaml.load_yaml("? [a, b]\n: 1\n")
    assert "found unhashable key" in str(exc.value)


def test_value_tag_key_loads_as_safe_load():
    """The ``=`` value tag has no own constructor (``flatten_mapping`` re-tags it to ``str``), so
    the duplicate check must leave it alone — same result as ``yaml.safe_load``."""
    text = "=: 1\nb: 2\n"
    assert spec_yaml.load_yaml(text) == yaml.safe_load(text) == {"=": 1, "b": 2}


@pytest.mark.parametrize("base", [yaml.SafeLoader, getattr(yaml, "CSafeLoader", None)])
def test_duplicate_key_parity_between_python_and_c_parsers(base, monkeypatch):
    """The duplicate check, key name and line numbers are identical with both PyYAML parsers."""
    if base is None:
        pytest.skip("PyYAML has no C loader")
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    text = "name: p\nroot: .\nname: q\n"
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        spec_yaml._parse_with(spec_yaml._strict_loader(base), text)
    msg = str(exc.value)
    assert "'name'" in msg
    assert "line 1" in msg and "line 3" in msg


def test_merge_semantics_parity_between_python_and_c_parsers():
    """Merge keys keep their standard semantics with the C parser too."""
    c_loader = getattr(yaml, "CSafeLoader", None)
    if c_loader is None:
        pytest.skip("PyYAML has no C loader")
    text = "a: &a\n  x: 1\n  y: 1\nb: &b\n  x: 2\nmerged:\n  <<: [*a, *b]\n"
    for base in (yaml.SafeLoader, c_loader):
        data = spec_yaml._parse_with(spec_yaml._strict_loader(base), text)
        assert data["merged"] == {"x": 1, "y": 1}


def test_load_yaml_reuses_parse_and_returns_independent_copies(monkeypatch):
    """Equal content is parsed once; mutating a returned document never affects later calls."""
    spec_yaml._parse_yaml.cache_clear()
    calls = []
    original = spec_yaml._parse_with

    def spy(loader_type, text):
        calls.append(text)
        return original(loader_type, text)

    monkeypatch.setattr(spec_yaml, "_parse_with", spy)
    text = "a:\n  b: [1, 2]\n  c: keep\n"
    first = spec_yaml.load_yaml(text)
    first["a"]["b"].append(3)
    first["a"]["c"] = "changed"
    second = spec_yaml.load_yaml(text)
    assert calls == [text]
    assert second == {"a": {"b": [1, 2], "c": "keep"}}


def test_base_loader_falls_back_to_python_without_c_parser(monkeypatch):
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    assert spec_yaml._base_loader() is yaml.SafeLoader


def test_load_yaml_cache_is_bounded():
    """The parse cache keeps only a limited number of entries."""
    spec_yaml._parse_yaml.cache_clear()
    for i in range(spec_yaml._YAML_CACHE_SIZE + 3):
        assert spec_yaml.load_yaml(f"key_{i}: {i}\n") == {f"key_{i}": i}
    info = spec_yaml._parse_yaml.cache_info()
    assert info.currsize == spec_yaml._YAML_CACHE_SIZE
    assert spec_yaml.load_yaml("key_0: 0\n") == {"key_0": 0}  # evicted: parsed again
    assert spec_yaml._parse_yaml.cache_info().currsize == spec_yaml._YAML_CACHE_SIZE


# ---------------------------------------------------------------- spec loading (validate/server/CLI)
def test_duplicate_loop_name_fails_validation(tmp_path):
    path = _spec_file(
        tmp_path,
        "name: p\n"
        "root: .\n"
        "loops:\n"
        "  review:\n"
        "    steps:\n"
        "      - type: shell\n"
        "        cmd: echo a\n"
        "  review:\n"
        "    steps:\n"
        "      - type: shell\n"
        "        cmd: echo b\n",
    )
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        specs.load_spec(path, check_root=False)
    msg = str(exc.value)
    assert "'review'" in msg
    assert "line 4" in msg  # first `review:`
    assert "line 8" in msg  # the copied header that dropped the first loop's steps


def test_duplicate_step_key_fails_validation(tmp_path):
    path = _spec_file(
        tmp_path,
        "name: p\nroot: .\nloops:\n  dev:\n    steps:\n      - type: shell\n        cmd: echo a\n        cmd: echo b\n",
    )
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        specs.load_spec(path, check_root=False)
    msg = str(exc.value)
    assert "'cmd'" in msg
    assert "line 7" in msg
    assert "line 8" in msg


def test_duplicate_top_level_key_fails_validation(tmp_path):
    path = _spec_file(tmp_path, "name: p\nname: q\nroot: .\nloops: {}\n")
    with pytest.raises(spec_yaml.DuplicateKeyError) as exc:
        specs.load_spec(path, check_root=False)
    msg = str(exc.value)
    assert "'name'" in msg
    assert "line 1" in msg
    assert "line 2" in msg


def test_load_spec_raw_rejects_duplicate_key(tmp_path):
    path = _spec_file(tmp_path, "name: p\nname: q\n")
    with pytest.raises(spec_yaml.DuplicateKeyError):
        specs.load_spec_raw(path)


def test_valid_spec_loads_unchanged(tmp_path):
    path = _spec_file(
        tmp_path,
        "name: p\nroot: .\nloops:\n  dev:\n    steps:\n      - type: shell\n        cmd: echo hi\n",
    )
    spec = specs.load_spec(path, check_root=False)
    assert spec["loops"]["dev"]["steps"][0]["cmd"] == "echo hi"


# ---------------------------------------------------------------- templates & examples still load
def test_bundled_templates_still_load():
    files = templates.template_files()
    assert files  # the bundled templates exist
    for name in files:
        data = spec_expand.load_template(name)
        assert isinstance(data.get("loop"), dict)


def test_template_with_duplicate_key_rejected(tmp_path, monkeypatch):
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    (tpl_dir / f"bad{config.TEMPLATE_SUFFIX}").write_text(
        "params:\n  a: 1\n  a: 2\nloop:\n  steps: []\n", encoding="utf-8"
    )
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", tpl_dir)
    with pytest.raises(spec_yaml.DuplicateKeyError):
        spec_expand.load_template("bad")


def test_example_spec_still_loads():
    path = config.PACKAGE_DIR / "examples" / "hello.fabrikant.yaml"
    data = spec_yaml.load_yaml(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data["name"] == "hello"
    assert isinstance(data["loops"], dict)
    assert specs.load_spec(path, check_root=False)["loops"]["greet"]["steps"]
