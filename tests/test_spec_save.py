"""Spec saving (save_spec): round-trip write preserving comments,
validation BEFORE the write, atomic replace, SpecUpdate payload parsing.

The test spec is deliberately commented — the core contract of save_spec is
that untouched parts (comments, order, other loops) survive.
"""

from __future__ import annotations

import json

import pytest

from fabrikant import specs

# The top comment, inline comment and loops comment must survive a
# save; the comment above `l1:` lies IN the loops section and is
# expected to be discarded when that section is replaced.
SPEC_YAML = """\
# Top comment (must survive)
name: p
description: old description
root: __ROOT__
notify:
  github_issue: true  # Inline comment (must survive)
max_parallel: 1
# Loops section (comment must survive)
loops:
  # l1 comment (lies in the loops section)
  l1:
    description: loop one
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: a, cmd: "echo a"}
  l2:
    triggers:
      - {type: cron}
    steps:
      - {type: shell, name: b, cmd: "echo b"}
"""


@pytest.fixture
def spec_file(projects_dir, tmp_path):
    f = projects_dir / "p.fabrikant.yaml"
    f.write_text(SPEC_YAML.replace("__ROOT__", str(tmp_path)))
    return f


def _all_loops(l1: dict | None = None, l2: dict | None = None) -> dict:
    """Both loops (default: unchanged) — PUT merges per loop (unknown keys preserved)."""
    return {
        "l1": l1
        or {
            "description": "loop one",
            "triggers": [{"type": "manual"}],
            "steps": [{"type": "shell", "name": "a", "cmd": "echo a"}],
        },
        "l2": l2 or {"triggers": [{"type": "cron"}], "steps": [{"type": "shell", "name": "b", "cmd": "echo b"}]},
    }


# ---------------------------------------------------------------- save_spec (YAML)
def test_save_spec_replaces_loop_and_preserves_comments(spec_file):
    update = specs.SpecUpdate(
        loops=_all_loops(
            l1={
                "description": "new",
                "triggers": [{"type": "manual"}],
                "steps": [{"type": "shell", "name": "a2", "cmd": "echo a2"}],
            }
        )
    )
    saved = specs.save_spec("p", update)
    assert saved["loops"]["l1"]["description"] == "new"
    assert saved["_path"] == str(spec_file)
    text = spec_file.read_text()
    # Comments of the untouched parts survive the round-trip write.
    assert "# Top comment (must survive)" in text
    assert "github_issue: true  # Inline comment (must survive)" in text
    assert "# Loops section (comment must survive)" in text
    # The rest of the spec (notify, l2) is preserved.
    assert "notify:" in text
    assert "l2:" in text
    # The file loads again via the normal path (atomic write ok).
    reloaded = specs.load_spec(spec_file)
    assert reloaded["loops"]["l1"]["steps"][0]["cmd"] == "echo a2"
    assert reloaded["loops"]["l2"]["steps"][0]["cmd"] == "echo b"


def test_save_spec_updates_project_fields_only(spec_file):
    update = specs.SpecUpdate(project_fields={"description": "new", "max_parallel": 4})
    saved = specs.save_spec("p", update)
    assert saved["description"] == "new"
    assert saved["max_parallel"] == 4
    text = spec_file.read_text()
    assert "description: new" in text
    assert "max_parallel: 4" in text
    # Loops + comment unchanged.
    assert "l1:" in text and "l2:" in text
    assert "# Top comment (must survive)" in text


def test_save_spec_validation_error_does_not_write(spec_file):
    before = spec_file.read_text()
    update = specs.SpecUpdate(loops=_all_loops(l1={"steps": [{"type": "shell"}]}))  # shell without cmd
    with pytest.raises(ValueError, match="shell ohne cmd"):
        specs.save_spec("p", update)
    assert spec_file.read_text() == before  # file untouched
    assert not list(spec_file.parent.glob("*.tmp"))  # no temp corpse (NamedTemporaryFile)


def test_save_spec_unknown_project(projects_dir):
    with pytest.raises(KeyError, match="unbekanntes Projekt"):
        specs.save_spec("nonexistent", specs.SpecUpdate(project_fields={"description": "x"}))


def test_save_spec_broken_spec_rejected(projects_dir, tmp_path):
    (projects_dir / "broken.fabrikant.yaml").write_text(
        f"root: {tmp_path}\nloops:\n  l1:\n    steps:\n      - type: bogus\n"
    )
    with pytest.raises(ValueError, match="defekte Spec"):
        specs.save_spec("broken", specs.SpecUpdate(project_fields={"description": "x"}))


def test_save_spec_json_stays_json(projects_dir, tmp_path):
    f = projects_dir / "pj.fabrikant.json"
    f.write_text(
        json.dumps(
            {"name": "pj", "root": str(tmp_path), "loops": {"l1": {"steps": [{"type": "shell", "cmd": "echo x"}]}}}
        )
    )
    saved = specs.save_spec("pj", specs.SpecUpdate(project_fields={"description": "d"}))
    assert saved["description"] == "d"
    data = json.loads(f.read_text())  # file stays valid JSON
    assert data["description"] == "d"
    assert data["loops"]["l1"]["steps"][0]["cmd"] == "echo x"


def test_save_spec_merges_loop_preserving_unknown_keys(spec_file):
    """Per-loop merge: unknown keys (worktree, retry) of the existing
    definition survive even if the payload does not contain them."""
    update = specs.SpecUpdate(
        loops={"l1": {"description": "new", "steps": [{"type": "shell", "name": "a2", "cmd": "echo a2"}]}}
    )
    specs.save_spec("p", update)
    text = spec_file.read_text()
    # l1: description + steps from the payload, triggers preserved from the original definition.
    assert "description: new" in text
    assert "echo a2" in text
    assert "type: manual" in text  # l1 trigger survives the merge
    # l2 completely untouched.
    assert "echo b" in text


def test_save_spec_remove_loops(spec_file):
    update = specs.SpecUpdate(remove_loops=["l2"])
    saved = specs.save_spec("p", update)
    assert "l2" not in saved["loops"]
    assert "l1" in saved["loops"]
    text = spec_file.read_text()
    assert "l2:" not in text
    assert "l1:" in text


def test_save_spec_optimistic_lock_conflict(spec_file):
    """base_hash ≠ current file hash → SpecConflict, file stays untouched."""
    before = spec_file.read_text()
    stale = "0" * 64
    with pytest.raises(specs.SpecConflict):
        specs.save_spec("p", specs.SpecUpdate(project_fields={"description": "x"}), base_hash=stale)
    assert spec_file.read_text() == before


def test_save_spec_optimistic_lock_ok(spec_file):
    """base_hash = current hash → save goes through, new hash is returned."""
    update = specs.SpecUpdate(project_fields={"description": "new"})
    saved = specs.save_spec("p", update, base_hash=specs.spec_hash(spec_file))
    assert saved["description"] == "new"
    assert saved["_hash"] == specs.spec_hash(spec_file)  # hash of the new file


def test_save_spec_name_without_name_field(projects_dir, tmp_path):
    """Spec without `name:` → the returned name comes from the canonical spec,
    not from the temp path (previously: `p.yaml` instead of `p`)."""
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'root: {tmp_path}\nloops:\n  l1:\n    steps:\n      - {{type: shell, cmd: "echo x"}}\n'
    )
    saved = specs.save_spec("p", specs.SpecUpdate(project_fields={"description": "d"}))
    assert saved["name"] == "p"


def test_save_spec_byte_preserves_untouched_sections(spec_file):
    """Untouched sections stay byte-identical (sequence indentation +
    no line breaks) — only the changed fields change."""
    before = spec_file.read_text()
    specs.save_spec("p", specs.SpecUpdate(project_fields={"max_parallel": 4}))
    after = spec_file.read_text()
    # The notify section (sequence indentation) is preserved exactly.
    assert "notify:\n  github_issue: true  # Inline comment (must survive)" in after
    # Only max_parallel changed.
    assert "max_parallel: 4" in after
    assert before.replace("max_parallel: 1", "max_parallel: 4") == after


# ---------------------------------------------------------------- load_spec_raw / spec_hash
def test_load_spec_raw_unexpanded(projects_dir, tmp_path):
    """load_spec_raw parses without expansion: vars stay literal, use: un-inlined,
    all loop keys preserved."""
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"root: {tmp_path}\nvars:\n  greet: hello\nloops:\n"
        "  l1:\n    worktree: false\n    retry: {max: 2}\n"
        '    steps:\n      - {type: shell, cmd: "echo ${greet}"}\n'
        "  l2:\n    use: some-template\n"
    )
    raw = specs.load_spec_raw(projects_dir / "p.fabrikant.yaml")
    assert raw["loops"]["l1"]["steps"][0]["cmd"] == "echo ${greet}"  # var literal
    assert raw["loops"]["l1"]["worktree"] is False  # unknown key preserved
    assert raw["loops"]["l1"]["retry"] == {"max": 2}
    assert raw["loops"]["l2"]["use"] == "some-template"  # use: not inlined
    assert "vars" in raw  # vars section stays (not expanded/removed)


def test_spec_hash_changes_on_edit(spec_file):
    h1 = specs.spec_hash(spec_file)
    assert len(h1) == 64
    spec_file.write_text(spec_file.read_text() + "# change\n")
    assert specs.spec_hash(spec_file) != h1


# ---------------------------------------------------------------- SpecUpdate.from_payload
def test_spec_update_from_payload_ok():
    u = specs.SpecUpdate.from_payload({"loops": {"l": {}}, "description": "d", "max_parallel": 2})
    assert u.loops == {"l": {}}
    assert u.project_fields == {"description": "d", "max_parallel": 2}


def test_spec_update_from_payload_empty():
    u = specs.SpecUpdate.from_payload({})
    assert u.loops is None and u.project_fields == {} and u.remove_loops == []


def test_spec_update_from_payload_remove_loops():
    u = specs.SpecUpdate.from_payload({"loops": {"l": {}}, "remove_loops": ["a", "b"]})
    assert u.remove_loops == ["a", "b"]


def test_spec_update_from_payload_remove_loops_not_list():
    with pytest.raises(ValueError, match="remove_loops"):
        specs.SpecUpdate.from_payload({"remove_loops": "a"})


def test_spec_update_from_payload_unknown_field():
    with pytest.raises(ValueError, match="unknown fields"):
        specs.SpecUpdate.from_payload({"name": "x"})


def test_spec_update_from_payload_loops_not_dict():
    with pytest.raises(ValueError, match="loops"):
        specs.SpecUpdate.from_payload({"loops": [1]})


def test_spec_update_from_payload_bad_types():
    with pytest.raises(ValueError, match="description"):
        specs.SpecUpdate.from_payload({"description": 5})
    with pytest.raises(ValueError, match="max_parallel"):
        specs.SpecUpdate.from_payload({"max_parallel": True})
    with pytest.raises(ValueError, match="max_parallel"):
        specs.SpecUpdate.from_payload({"max_parallel": "2"})


TEMPLATE_YAML = """\
params: {}
loop:
  triggers:
    - {type: cron}
  steps:
    - {type: shell, name: tpl-a, cmd: "echo a"}
    - {type: shell, name: tpl-b, cmd: "echo b"}
"""


@pytest.fixture
def use_spec_file(projects_dir, tmp_path):
    """Spec with a `use:` template loop without its own triggers/steps."""
    (projects_dir / "templates").mkdir()
    (projects_dir / "templates" / "base.loop.yaml").write_text(TEMPLATE_YAML)
    f = projects_dir / "p.fabrikant.yaml"
    f.write_text(f"name: p\nroot: {tmp_path}\nloops:\n  t:\n    use: base\n    description: old\n")
    return f


def test_save_spec_use_loop_keeps_template_steps(use_spec_file):
    """Change only the description of a `use:` loop: no steps/triggers in
    the file, the expanded loop keeps the template triggers + steps."""
    raw = specs.load_spec_raw(use_spec_file)["loops"]["t"]
    saved = specs.save_spec("p", specs.SpecUpdate(loops={"t": {**raw, "description": "new"}}))
    loop = saved["loops"]["t"]
    assert [s["name"] for s in loop["steps"]] == ["tpl-a", "tpl-b"]
    assert loop["triggers"] == [{"type": "cron"}]
    text = use_spec_file.read_text()
    assert "description: new" in text
    assert "steps:" not in text and "triggers:" not in text


def test_save_spec_use_loop_empty_steps_rejected(use_spec_file):
    """`steps: []` overwrites the template steps → validation fails,
    the file stays untouched (reason the client must not send empty lists
    in `use:` loops)."""
    before = use_spec_file.read_text()
    with pytest.raises(ValueError):
        specs.save_spec("p", specs.SpecUpdate(loops={"t": {"use": "base", "steps": []}}))
    assert use_spec_file.read_text() == before
