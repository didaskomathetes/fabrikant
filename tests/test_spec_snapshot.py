"""Spec snapshot per run (ADR 0075 stage 2): expanded spec + referenced files, stored with the run;
resume uses the snapshot, never the meanwhile-changed spec."""

from __future__ import annotations

import base64
import os

import pytest

from fabrikant import config, spec_snapshot, specs
from fabrikant.engine import run_loop
from fabrikant.failures import SetupError
from fabrikant.runstore import STORE, BaseRunStore


def _spec(tmp_path, step: dict, name: str = "snap") -> dict:
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir(exist_ok=True)
    return {
        "name": name,
        "root": str(tmp_path),
        "_path": str(spec_dir / f"{name}.fabrikant.yaml"),
        "loops": {"s": {"steps": [step]}},
    }


def _agent(prompt_file):
    return {"type": "agent", "name": "a", "prompt_file": prompt_file}


# ---------------------------------------------------------------- build / restore


def test_build_is_deterministic_stores_only_named_files_and_restores(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/main.sh"})
    scripts = tmp_path / "specs" / "scripts"
    scripts.mkdir()
    (scripts / "main.sh").write_text("#!/bin/sh\necho main\n")
    (scripts / "helper.sh").write_text("echo a neighbour that is not named\n")
    (scripts / ".env").write_text("SECRET=1\n")
    (scripts / "id_rsa").write_text("PRIVATE KEY\n")
    os.chmod(scripts / "main.sh", 0o755)
    spec["snapshot_files"] = ["scripts/helper.sh"]

    first = spec_snapshot.build_snapshot(spec)
    second = spec_snapshot.build_snapshot(spec)
    assert first == second
    assert first["hash"] == spec_snapshot.snapshot_hash({k: v for k, v in first.items() if k != "hash"})
    assert [f["path"] for f in first["files"]] == ["scripts/helper.sh", "scripts/main.sh"]
    assert spec_snapshot.snapshot_errors(spec) == []

    dest = tmp_path / "restored"
    restored = spec_snapshot.restore_snapshot(first, dest)
    assert restored["_path"] == str(dest / spec_snapshot.SNAPSHOT_SPEC_NAME)
    assert (dest / "scripts" / "helper.sh").read_text().startswith("echo a neighbour")
    assert os.access(dest / "scripts" / "main.sh", os.X_OK)  # executable bit survives
    assert not os.access(dest / "scripts" / "helper.sh", os.X_OK)
    assert not (dest / "scripts" / ".env").exists() and not (dest / "scripts" / "id_rsa").exists()


def test_snapshot_stores_retry_defaults_and_drops_other_internal_keys(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "true"})
    spec["_other"] = "drop me"
    defaults = {"s": {"max": 1, "backoff": ["5m"]}}
    spec[config.TEMPLATE_RETRY_DEFAULTS_KEY] = defaults
    snapshot = spec_snapshot.build_snapshot(spec)
    assert snapshot["spec"][config.TEMPLATE_RETRY_DEFAULTS_KEY] == defaults
    assert "_other" not in snapshot["spec"] and "_path" not in snapshot["spec"]
    restored = spec_snapshot.restore_snapshot(snapshot, tmp_path / "out")
    assert restored[config.TEMPLATE_RETRY_DEFAULTS_KEY] == defaults


def test_scripts_dir_is_not_walked_secrets_and_unnamed_scripts_stay_out(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/main.sh"})
    scripts = tmp_path / "specs" / "scripts"
    scripts.mkdir()
    (scripts / "main.sh").write_text("echo main\n")
    (scripts / "other.sh").write_text("echo not named\n")
    (scripts / ".env").write_text("SECRET=1\n")
    (scripts / "id_rsa").write_text("PRIVATE KEY\n")
    snapshot = spec_snapshot.build_snapshot(spec)
    assert [f["path"] for f in snapshot["files"]] == ["scripts/main.sh"]
    assert ".env" not in str(snapshot) and "id_rsa" not in str(snapshot["files"])


def test_snapshot_files_missing_dotdot_absolute_and_symlink_escape_are_refused_naming_the_file(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "true"})
    specs_dir = tmp_path / "specs"
    (tmp_path / "outside.txt").write_text("secret\n")
    os.symlink(tmp_path / "outside.txt", specs_dir / "link.txt")
    os.symlink(tmp_path, specs_dir / "linkdir")
    for entry in (
        "gone.txt",
        "../outside.txt",
        "scripts/../../outside.txt",
        "/etc/hostname",
        "link.txt",
        "linkdir/outside.txt",
    ):
        spec["snapshot_files"] = [entry]
        errors = spec_snapshot.load_snapshot_errors(spec)
        assert len(errors) == 1 and entry in errors[0], (entry, errors)
        with pytest.raises(ValueError, match="snapshot_files"):
            spec_snapshot.build_snapshot(spec)


def test_errors_name_the_step(tmp_path):
    spec = _spec(tmp_path, _agent("nope.md"))
    assert any("nope.md" in e and "step a" in e.lower() for e in spec_snapshot.snapshot_errors(spec))


def test_helpers_are_snapshotted_without_being_named_in_cmd(tmp_path):
    spec = _spec(
        tmp_path,
        {
            "type": "shell",
            "name": "scan",
            "cmd": "bash scripts/main.sh",
            "sandboxed": True,
            "helpers": ["scripts/probe.py", "report.py"],
        },
    )
    scripts = tmp_path / "specs" / "scripts"
    scripts.mkdir()
    (scripts / "main.sh").write_text("#!/bin/sh\necho main\n")
    (scripts / "probe.py").write_text("print(1)\n")
    (scripts / "report.py").write_text("print(2)\n")
    assert spec_snapshot.snapshot_errors(spec) == []
    files = spec_snapshot.build_snapshot(spec)["files"]
    assert [f["path"] for f in files] == ["scripts/main.sh", "scripts/probe.py", "scripts/report.py"]


def test_helpers_bare_names_resolve_under_scripts_not_the_spec_root(tmp_path):
    spec = _spec(
        tmp_path,
        {
            "type": "shell",
            "name": "scan",
            "cmd": "bash scripts/main.sh",
            "sandboxed": True,
            "helpers": ["report.py", "fabrikant.env"],
        },
    )
    scripts = tmp_path / "specs" / "scripts"
    scripts.mkdir()
    (scripts / "main.sh").write_text("#!/bin/sh\n")
    (scripts / "report.py").write_text("print(2)\n")
    (tmp_path / "specs" / "report.py").write_text("print(unrelated)\n")
    (tmp_path / "specs" / "fabrikant.env").write_text("TOKEN=x\n")
    assert spec_snapshot.snapshot_errors(spec) == []
    files = spec_snapshot.build_snapshot(spec)["files"]
    assert [f["path"] for f in files] == ["scripts/main.sh", "scripts/report.py"]


def test_helpers_dotdot_absolute_and_empty_refused_or_ignored_in_snapshot(tmp_path):
    spec = _spec(
        tmp_path,
        {
            "type": "shell",
            "name": "scan",
            "cmd": "bash scripts/main.sh",
            "sandboxed": True,
            "helpers": ["scripts/../secret.env", "/etc/passwd", ""],
        },
    )
    scripts = tmp_path / "specs" / "scripts"
    scripts.mkdir()
    (scripts / "main.sh").write_text("#!/bin/sh\n")
    (tmp_path / "specs" / "secret.env").write_text("TOKEN=x\n")
    errors = spec_snapshot.snapshot_errors(spec)
    assert any("scripts/../secret.env" in e and ".." in e for e in errors)
    assert any("/etc/passwd" in e for e in errors)
    assert not any("secret.env" in f["path"] for f in spec_snapshot.build_snapshot(_without_errors(spec))["files"])


def _without_errors(spec: dict) -> dict:
    """Copy of ``spec`` with only the safe helper for a build assertion."""
    clean = {
        **spec,
        "loops": {**spec["loops"], "s": {**spec["loops"]["s"], "steps": [{**spec["loops"]["s"]["steps"][0]}]}},
    }
    clean["loops"]["s"]["steps"][0]["helpers"] = []
    return clean


def test_snapshot_files_oversize_refused(tmp_path, monkeypatch):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "true"})
    (tmp_path / "specs" / "big.txt").write_text("12345")
    spec["snapshot_files"] = ["big.txt"]
    monkeypatch.setattr(spec_snapshot, "MAX_FILE_BYTES", 4)
    assert any("big.txt" in e for e in spec_snapshot.snapshot_errors(spec))


def test_snapshot_files_is_a_valid_spec_key_and_validated(tmp_path):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "d.txt").write_text("d\n")
    path = tmp_path / "specs" / "snap.fabrikant.yaml"
    path.write_text(
        f"name: snap\nroot: {tmp_path}\nsnapshot_files: [d.txt]\nloops:\n  s:\n    steps:\n      - {{type: shell, name: x, cmd: 'true'}}\n"
    )
    assert specs.load_spec(path)["snapshot_files"] == ["d.txt"]
    path.write_text(path.read_text().replace("[d.txt]", "[gone.txt]"))
    with pytest.raises(ValueError, match="gone.txt"):
        specs.load_spec(path)
    path.write_text(path.read_text().replace("[gone.txt]", "[1]"))
    with pytest.raises(ValueError):
        specs.load_spec(path)


def test_prompt_file_next_to_spec_is_snapshotted(tmp_path):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "p.md").write_text("prompt body\n")
    spec = _spec(tmp_path, _agent("p.md"))
    snapshot = spec_snapshot.build_snapshot(spec)
    assert [f["path"] for f in snapshot["files"]] == ["p.md"]
    dest = tmp_path / "out"
    restored = spec_snapshot.restore_snapshot(snapshot, dest)
    assert (dest / "p.md").read_text() == "prompt body\n"
    assert restored["loops"]["s"]["steps"][0]["prompt_file"] == "p.md"


def test_absolute_prompt_file_under_spec_dir_is_rewritten_relative(tmp_path):
    (tmp_path / "specs").mkdir()
    prompt = tmp_path / "specs" / "p.md"
    prompt.write_text("body\n")
    spec = _spec(tmp_path, _agent(str(prompt)))
    snapshot = spec_snapshot.build_snapshot(spec)
    assert snapshot["spec"]["loops"]["s"]["steps"][0]["prompt_file"] == "p.md"
    assert "_path" not in snapshot["spec"]


def test_bundled_package_prompt_file_is_not_snapshotted(tmp_path):
    # Relay creation prompts live in the package and ship with the orchestrator image.
    spec = _spec(tmp_path, _agent("prompts/relay/session.prompt.md"))
    assert spec_snapshot.snapshot_errors(spec) == []
    assert spec_snapshot.build_snapshot(spec)["files"] == []


def test_home_fallback_script_reference_is_snapshotted(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "scripts").mkdir(parents=True)
    (home / "scripts" / "h.sh").write_text("echo home helper\n")
    monkeypatch.setattr(config, "FABRIKANT_HOME", home)
    monkeypatch.setattr(config, "DATA_DIR", home)
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/h.sh"})
    snapshot = spec_snapshot.build_snapshot(spec)
    assert [f["path"] for f in snapshot["files"]] == ["scripts/h.sh"]


def test_missing_worktree_script_reference_is_not_an_error(tmp_path):
    # `scripts/…` that resolve nowhere are the target repo's own (worktree) scripts — documented limit.
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/from-worktree.sh"})
    assert spec_snapshot.snapshot_errors(spec) == []


# ---------------------------------------------------------------- refusals


def test_missing_prompt_file_refused_by_snapshot_validate_and_load(tmp_path):
    spec = _spec(tmp_path, _agent("nope.md"))
    errors = spec_snapshot.snapshot_errors(spec)
    assert len(errors) == 1 and "nope.md" in errors[0]
    # Load agrees with validate/snapshot (ADR 0075 stage 2): a missing prompt refuses the spec at load.
    assert spec_snapshot.load_snapshot_errors(spec) == errors
    with pytest.raises(ValueError, match="nope"):
        spec_snapshot.build_snapshot(spec)
    spec_path = tmp_path / "specs" / "snap.fabrikant.yaml"
    spec_path.write_text(
        f"name: snap\nroot: {tmp_path}\nloops:\n  s:\n    steps:\n      - {{'type': 'agent', 'name': 'a', 'prompt_file': 'nope.md'}}\n"
    )
    with pytest.raises(ValueError, match="nope"):
        specs.load_spec(spec_path)


def test_build_snapshot_for_one_loop_ignores_other_loops_broken_reference(tmp_path):
    (tmp_path / "specs").mkdir(exist_ok=True)
    (tmp_path / "specs" / "ok.md").write_text("ok prompt\n")
    spec = {
        "name": "snap",
        "root": str(tmp_path),
        "_path": str(tmp_path / "specs" / "snap.fabrikant.yaml"),
        "loops": {
            "good": {"steps": [_agent("ok.md")]},
            "bad": {"steps": [_agent("missing.md")]},
        },
    }
    with pytest.raises(ValueError, match="missing"):
        spec_snapshot.build_snapshot(spec)  # unscoped: the whole spec must be snapshotable
    with pytest.raises(ValueError, match="missing"):
        spec_snapshot.build_snapshot(spec, loop_name="bad")
    snapshot = spec_snapshot.build_snapshot(spec, loop_name="good")
    assert [f["path"] for f in snapshot["files"]] == ["ok.md"]  # good loop snapshotted, bad left out
    assert spec_snapshot.snapshot_errors(spec)  # the full check (validate) still refuses the spec


def test_absolute_prompt_outside_spec_dir_refused_at_load(tmp_path):
    outside = tmp_path / "elsewhere.md"
    outside.write_text("secret prompt from elsewhere\n")
    spec = _spec(tmp_path, _agent(str(outside)))
    assert spec_snapshot.load_snapshot_errors(spec)
    spec_path = tmp_path / "specs" / "snap.fabrikant.yaml"
    spec_path.write_text(
        f"name: snap\nroot: {tmp_path}\nloops:\n  s:\n    steps:\n      - {{'type': 'agent', 'name': 'a', 'prompt_file': {str(outside)!r}}}\n"
    )
    with pytest.raises(ValueError, match="outside the spec directory|außerhalb des Spec-Verzeichnisses"):
        specs.load_spec(spec_path)


def test_symlinked_prompt_and_named_script_refused(tmp_path):
    (tmp_path / "specs").mkdir()
    (tmp_path / "real.md").write_text("body\n")
    os.symlink(tmp_path / "real.md", tmp_path / "specs" / "p.md")
    spec = _spec(tmp_path, _agent("p.md"))
    assert any("p.md" in e for e in spec_snapshot.snapshot_errors(spec))

    (tmp_path / "specs" / "scripts").mkdir()
    os.symlink(tmp_path / "real.md", tmp_path / "specs" / "scripts" / "linked.sh")
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/linked.sh"})
    assert any("linked.sh" in e for e in spec_snapshot.snapshot_errors(spec))


def test_dotdot_script_reference_refused(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "name": "x", "cmd": "bash scripts/../escape.sh"})
    assert any(".." in e for e in spec_snapshot.load_snapshot_errors(spec))


def test_oversized_file_refused(tmp_path, monkeypatch):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "p.md").write_text("12345")
    monkeypatch.setattr(spec_snapshot, "MAX_FILE_BYTES", 4)
    spec = _spec(tmp_path, _agent("p.md"))
    assert any("p.md" in e for e in spec_snapshot.load_snapshot_errors(spec))


def test_spec_without_path_has_no_snapshot_errors():
    assert spec_snapshot.snapshot_errors({"loops": {"s": {"steps": [_agent("p.md")]}}}) == []


# ---------------------------------------------------------------- restore hardening


def test_restore_refuses_traversal_and_tampered_content(tmp_path):
    dest = tmp_path / "out"
    evil = {"version": 1, "spec": {"name": "x"}, "files": [{"path": "../evil", "content": "eA=="}]}
    with pytest.raises(ValueError, match="invalid|ungültig"):
        spec_snapshot.restore_snapshot(evil, dest)
    tampered = {
        "version": 1,
        "spec": {"name": "x"},
        "files": [{"path": "p.md", "content": base64.b64encode(b"other").decode(), "sha256": "0" * 64}],
    }
    with pytest.raises(ValueError, match="[Hh]ash"):
        spec_snapshot.restore_snapshot(tampered, dest)
    with pytest.raises(ValueError, match="version|Version"):
        spec_snapshot.restore_snapshot({"version": 99, "spec": {}, "files": []}, dest)


# ---------------------------------------------------------------- store


def test_snapshot_store_roundtrip_and_replace(store):
    store.create("p", "r1", {"id": "r1", "project": "p", "loop": "l", "status": "running"})
    snap = {"version": 1, "spec": {"name": "x"}, "files": [], "hash": "abc"}
    assert store.get_spec_snapshot("r1") is None
    assert store.put_spec_snapshot("r1", snap) is True
    assert store.get_spec_snapshot("r1") == snap
    assert store.put_spec_snapshot("r1", {**snap, "hash": "def"}) is True  # replace, one row
    assert store.get_spec_snapshot("r1")["hash"] == "def"
    assert store.get_spec_snapshot("unknown") is None
    assert store.put_spec_snapshot("bad/id", snap) is False
    # atomic with the record: create(..., spec_snapshot=...) stores both or neither
    store.create(
        "p", "r2", {"id": "r2", "project": "p", "loop": "l", "status": "running"}, spec_snapshot={**snap, "hash": "ghi"}
    )
    assert store.get_spec_snapshot("r2") == {**snap, "hash": "ghi"}


def test_base_store_keeps_no_snapshot():
    class _Minimal(BaseRunStore):
        def _modify(self, project, run_id, mutate):
            raise NotImplementedError

        def get_record(self, run_id, project=None):
            return None

        def load_records(self, project=None, status=None):
            return []

        def load_report(self, project=None):
            raise NotImplementedError

        def loop_triggers(self, project, loop, statuses=None):
            return set()

        def search(self, query):
            return []

    minimal = _Minimal()
    assert minimal.put_spec_snapshot("r1", {}) is False
    assert minimal.get_spec_snapshot("r1") is None


def test_write_with_snapshot_on_store_without_snapshots_is_best_effort():
    """A store that keeps no snapshots (put -> False, the BaseRunStore default) must not fail a fresh
    run's record write: the snapshot is ignored, the record is written (no run stuck in `running`)."""

    class _NoSnapshots(BaseRunStore):
        def _modify(self, project, run_id, mutate):
            return mutate(None)

        def get_record(self, run_id, project=None):
            return None

        def load_records(self, project=None, status=None):
            return []

        def load_report(self, project=None):
            raise NotImplementedError

        def loop_triggers(self, project, loop, statuses=None):
            return set()

        def search(self, query):
            return []

    record = {"id": "r1", "project": "p", "loop": "l", "status": "running"}
    written = _NoSnapshots().write("p", "r1", record, allow_missing=True, spec_snapshot={"version": 1})
    assert written is record


# ---------------------------------------------------------------- engine: stored at start, used on resume


def _write_spec_file(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        "\n".join([f"name: {name}", f"root: {root}", "loops:", "  s:", "    steps:", body]) + "\n"
    )


def test_fresh_run_stores_snapshot_and_resume_ignores_changed_spec(runs_dir, projects_dir, tmp_path):
    steps = (
        "- name: gated\n  type: shell\n"
        f"  cmd: touch {tmp_path}/from-snapshot\n"
        "  approval_when:\n    label: [close]\n"
        "- name: after\n  type: shell\n  cmd: echo after\n"
    )
    _write_spec_file(projects_dir, tmp_path, "snap_resume", steps)
    rec = run_loop("snap_resume", "s", initial_vars={"label": "close"})
    assert rec["status"] == "needs_approval"
    stored = STORE.get_spec_snapshot(rec["id"])
    assert stored is not None and stored["spec"]["name"] == "snap_resume"

    changed = steps.replace("from-snapshot", "from-changed-spec")
    _write_spec_file(projects_dir, tmp_path, "snap_resume", changed)
    from helpers import approve_gate

    approve_gate("snap_resume", rec["id"])
    rec2 = run_loop("snap_resume", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    assert (tmp_path / "from-snapshot").exists()  # the snapshot's cmd ran …
    assert not (tmp_path / "from-changed-spec").exists()  # … not the meanwhile-changed spec's
    assert (runs_dir / "snap_resume" / f"{rec['id']}.spec-snapshot").is_dir()


def test_resume_after_spec_deleted_uses_snapshot(runs_dir, projects_dir, tmp_path):
    """The snapshot is fetched before the current spec is loaded: a spec deleted (or renamed, or
    meanwhile invalid) after the pause cannot block the resume (#67)."""
    steps = (
        "- name: gated\n  type: shell\n"
        f"  cmd: touch {tmp_path}/from-snapshot-gone\n"
        "  approval_when:\n    label: [close]\n"
        "- name: after\n  type: shell\n  cmd: echo after\n"
    )
    _write_spec_file(projects_dir, tmp_path, "snap_gone", steps)
    rec = run_loop("snap_gone", "s", initial_vars={"label": "close"})
    assert rec["status"] == "needs_approval"

    (projects_dir / "snap_gone.fabrikant.yaml").unlink()
    from helpers import approve_gate

    approve_gate("snap_gone", rec["id"])
    rec2 = run_loop("snap_gone", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    assert (tmp_path / "from-snapshot-gone").exists()


def test_absolute_prompt_under_home_is_snapshotted_relative(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "p.md").write_text("home prompt\n")
    monkeypatch.setattr(config, "FABRIKANT_HOME", home)
    monkeypatch.setattr(config, "DATA_DIR", home)
    spec = _spec(tmp_path, _agent(str(home / "p.md")))
    snapshot = spec_snapshot.build_snapshot(spec)
    assert [f["path"] for f in snapshot["files"]] == ["p.md"]
    assert snapshot["spec"]["loops"]["s"]["steps"][0]["prompt_file"] == "p.md"


def test_snapshot_limits_refuse(tmp_path, monkeypatch):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "p.md").write_text("12345")
    spec = _spec(tmp_path, _agent("p.md"))
    monkeypatch.setattr(spec_snapshot, "MAX_FILES", 0)
    assert any("files" in e or "Dateien" in e for e in spec_snapshot.snapshot_errors(spec))
    monkeypatch.setattr(spec_snapshot, "MAX_FILES", 500)
    monkeypatch.setattr(spec_snapshot, "MAX_TOTAL_BYTES", 1)
    assert spec_snapshot.snapshot_errors(spec)


def test_restore_refuses_non_mapping_file_entry(tmp_path):
    with pytest.raises(ValueError):
        spec_snapshot.restore_snapshot({"version": 1, "spec": {}, "files": [42]}, tmp_path / "out")


def test_get_spec_snapshot_refuses_corrupt_json(store):
    from sqlalchemy import text

    store.create("p", "r1", {"id": "r1", "project": "p", "loop": "l", "status": "running"})
    store.put_spec_snapshot("r1", {"version": 1, "spec": {}, "files": []})
    with store.engine.begin() as conn:
        conn.execute(text("UPDATE spec_snapshots SET data = 'not json' WHERE run_id = 'r1'"))
    with pytest.raises(Exception, match="snapshot"):
        store.get_spec_snapshot("r1")


def test_validate_cli_refuses_missing_prompt_file(tmp_path, capsys):
    from fabrikant import cli

    spec = tmp_path / "v.fabrikant.yaml"
    spec.write_text(
        f"name: v\nroot: {tmp_path}\nloops:\n  s:\n    steps:\n      - {{type: agent, name: a, prompt_file: missing.md}}\n"
    )
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", str(spec)])
    assert e.value.code == 1
    assert "missing.md" in capsys.readouterr().out


def test_resume_with_tampered_snapshot_refused(runs_dir, projects_dir, tmp_path):
    steps = (
        "- name: gated\n  type: shell\n  cmd: echo gated\n  approval_when:\n    label: [close]\n"
        "- name: after\n  type: shell\n  cmd: echo after\n"
    )
    _write_spec_file(projects_dir, tmp_path, "snap_bad", steps)
    rec = run_loop("snap_bad", "s", initial_vars={"label": "close"})
    assert rec["status"] == "needs_approval"
    STORE.put_spec_snapshot(rec["id"], {"version": 99, "spec": {}, "files": []})
    with pytest.raises(SetupError, match="version|Version"):
        run_loop("snap_bad", "s", resume_id=rec["id"])


def test_fresh_run_with_missing_prompt_refused_before_record(projects_dir, tmp_path):
    (projects_dir / "p2.md").exists()  # noqa: B018 — clarity: no prompt file next to the spec
    _write_spec_file(
        projects_dir,
        tmp_path,
        "snap_missing",
        "- name: a\n  type: agent\n  prompt_file: missing.md\n",
    )
    with pytest.raises(SetupError, match="missing.md"):
        run_loop("snap_missing", "s")
    assert STORE.load_records("snap_missing") == []


def test_fresh_run_refused_at_load_when_other_loop_has_missing_prompt(projects_dir, tmp_path):
    """Load/validate/run start agree: a missing prompt in any loop makes the whole spec invalid at
    load, so neither loop's run starts (per-loop scoping in build_snapshot only covers a file deleted
    between load and run start, see test_build_snapshot_for_one_loop_ignores_other_loops_broken_reference)."""
    root = tmp_path / "root-two-loops"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / "two.fabrikant.yaml").write_text(
        "\n".join(
            [
                "name: two",
                f"root: {root}",
                "loops:",
                "  good:",
                "    steps:",
                "      - {name: ok, type: shell, cmd: 'echo ok'}",
                "  bad:",
                "    steps:",
                "      - {name: a, type: agent, prompt_file: missing.md}",
            ]
        )
        + "\n"
    )
    with pytest.raises(SetupError, match="missing.md"):
        run_loop("two", "good")
    with pytest.raises(SetupError, match="missing.md"):
        run_loop("two", "bad")
    assert STORE.load_records("two") == []
