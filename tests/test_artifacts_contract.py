"""Run artifacts port (#141.1): contract tests parametrized over the registered adapters (ADR 0082).

Every adapter must store/fetch/delete whole artifacts, enforce the size limit, report a missing
artifact as a typed error, and stay safe under concurrent writers to the same run.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fabrikant import config, runartifacts
from fabrikant.runartifacts import (
    DIR_ENV,
    STORE_ENV,
    AgentState,
    AgentStateError,
    Artifact,
    ArtifactError,
    ArtifactKind,
    ArtifactNotFound,
    ArtifactRef,
    ArtifactStore,
    ArtifactStoreError,
    ArtifactTooLarge,
    DatabaseStore,
    DirectoryStore,
    StoreName,
    configured_store,
    store_for,
)

PROJECT = "demo"
RID = "20261217T000000Z-art-ifacts"


def _ensure_run(run_id: str = RID, project: str = PROJECT) -> None:
    """The database adapter's chunks hang off a run record."""
    from fabrikant.runstore import STORE

    if STORE.get_record(run_id, project) is None:
        STORE.create(
            project,
            run_id,
            {"id": run_id, "loop": "l", "status": "running", "started": "2026-12-17T00:00:00+00:00"},
        )


@pytest.fixture(params=list(StoreName), ids=[name.value for name in StoreName])
def store(request, tmp_path, monkeypatch) -> ArtifactStore:
    """Each registered adapter, configured through the environment like an installation."""
    monkeypatch.setenv(STORE_ENV, request.param.value)
    monkeypatch.setenv(DIR_ENV, str(tmp_path / "artifacts"))
    resolved = configured_store()
    if resolved.name is StoreName.DATABASE:
        _ensure_run()
    return resolved


class TestArtifactModels:
    def test_ref_roundtrip_and_kind_coercion(self):
        ref = ArtifactRef(PROJECT, RID, "workspace-bundle")  # type: ignore[arg-type]
        assert ref.kind is ArtifactKind.WORKSPACE_BUNDLE
        assert Artifact(ref, b"abc").size == 3

    @pytest.mark.parametrize(
        ("project", "run_id", "kind"),
        [
            ("", RID, ArtifactKind.AGENT_STATE),
            ("../evil", RID, ArtifactKind.AGENT_STATE),
            (PROJECT, "", ArtifactKind.AGENT_STATE),
            (PROJECT, "a/b", ArtifactKind.AGENT_STATE),
            (PROJECT, RID, "not-a-kind"),
            ("a\x00b", RID, ArtifactKind.AGENT_STATE),
            (PROJECT, "x\x00y", ArtifactKind.AGENT_STATE),
        ],
    )
    def test_invalid_ref_is_rejected(self, project, run_id, kind):
        with pytest.raises(ArtifactError):
            ArtifactRef(project, run_id, kind)

    def test_agent_state_roundtrip(self):
        state = AgentState(session_ids=("s1", "s2"), checkpoints=("c1",))
        raw = state.to_bytes()
        assert raw == b'{"checkpoints": ["c1"], "session_ids": ["s1", "s2"]}'
        assert AgentState.from_bytes(raw) == state
        assert AgentState.from_bytes(b"{}") == AgentState()
        assert AgentState.from_bytes(b'{"session_ids": []}') == AgentState()

    @pytest.mark.parametrize(
        "raw",
        [
            b"\xff",
            b"not json",
            b"[]",
            b'{"session_ids": "s1"}',
            b'{"checkpoints": [1]}',
        ],
    )
    def test_agent_state_rejects_malformed_data(self, raw):
        with pytest.raises(AgentStateError):
            AgentState.from_bytes(raw)


class TestContract:
    def test_put_get_delete_roundtrip_each_kind(self, store):
        for kind, data in (
            (ArtifactKind.CHECKPOINT, b"checkpoint-bytes"),
            (ArtifactKind.WORKSPACE_BUNDLE, b"bundle-bytes"),
            (ArtifactKind.AGENT_STATE, AgentState(("s1",), ("c1",)).to_bytes()),
        ):
            assert not store.exists(PROJECT, RID, kind)
            store.put(PROJECT, RID, kind, data)
            assert store.exists(PROJECT, RID, kind)
            assert store.get(PROJECT, RID, kind) == data
            store.delete(PROJECT, RID, kind)
            assert not store.exists(PROJECT, RID, kind)
            with pytest.raises(ArtifactNotFound):
                store.get(PROJECT, RID, kind)

    def test_put_replaces_and_delete_is_idempotent(self, store):
        kind = ArtifactKind.AGENT_STATE
        store.put(PROJECT, RID, kind, b"first")
        store.put(PROJECT, RID, kind, b"second")
        assert store.get(PROJECT, RID, kind) == b"second"
        store.delete(PROJECT, RID, kind)
        store.delete(PROJECT, RID, kind)  # deleting a missing artifact is no error

    def test_missing_artifact_is_typed_error(self, store):
        with pytest.raises(ArtifactNotFound) as excinfo:
            store.get(PROJECT, RID, ArtifactKind.WORKSPACE_BUNDLE)
        assert isinstance(excinfo.value, ArtifactStoreError)
        assert RID in str(excinfo.value)

    def test_size_limit(self, store, monkeypatch):
        kind = ArtifactKind.WORKSPACE_BUNDLE
        monkeypatch.setattr(runartifacts, "MAX_BYTES", 5)
        store.put(PROJECT, RID, kind, b"12345")  # exactly at the limit
        with pytest.raises(ArtifactTooLarge):
            store.put(PROJECT, RID, kind, b"123456")
        assert store.get(PROJECT, RID, kind) == b"12345"  # rejected write left the old version intact

    def test_artifacts_are_isolated_by_run_and_kind(self, store):
        refs = [
            (RID, ArtifactKind.WORKSPACE_BUNDLE),
            (RID, ArtifactKind.AGENT_STATE),
            ("other-run", ArtifactKind.WORKSPACE_BUNDLE),
        ]
        if store.name is StoreName.DATABASE:
            _ensure_run("other-run")
        for i, (run_id, kind) in enumerate(refs):
            store.put(PROJECT, run_id, kind, bytes([i]))
        for i, (run_id, kind) in enumerate(refs):
            assert store.get(PROJECT, run_id, kind) == bytes([i])

    def test_concurrent_writers_same_run_are_safe(self, store):
        kind = ArtifactKind.WORKSPACE_BUNDLE
        payloads = [f"payload-{i}-".encode() * 200 for i in range(8)]
        start = threading.Barrier(len(payloads) + 2)
        seen: list[bytes] = []
        errors: list[BaseException] = []

        def write(payload: bytes) -> None:
            try:
                start.wait(timeout=5)
                for _ in range(10):
                    store.put(PROJECT, RID, kind, payload)
            except BaseException as exc:  # pragma: no cover - surfaces in the assertion below
                errors.append(exc)

        def read() -> None:
            try:
                start.wait(timeout=5)
                for _ in range(40):
                    if store.exists(PROJECT, RID, kind):
                        seen.append(store.get(PROJECT, RID, kind))
            except BaseException as exc:  # pragma: no cover - surfaces in the assertion below
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=len(payloads) + 2) as pool:
            futures = [pool.submit(write, p) for p in payloads]
            futures += [pool.submit(read) for _ in range(2)]
            for future in futures:
                future.result()
        assert errors == []
        assert all(data in payloads for data in seen)  # no partial/torn artifacts
        assert store.get(PROJECT, RID, kind) in payloads

    def test_concurrent_writers_different_kinds(self, store):
        kinds = [ArtifactKind.WORKSPACE_BUNDLE, ArtifactKind.AGENT_STATE]
        barrier = threading.Barrier(len(kinds))

        def write(kind: ArtifactKind) -> None:
            barrier.wait(timeout=5)
            store.put(PROJECT, RID, kind, kind.value.encode())

        with ThreadPoolExecutor(max_workers=len(kinds)) as pool:
            list(pool.map(write, kinds))
        for kind in kinds:
            assert store.get(PROJECT, RID, kind) == kind.value.encode()

    def test_delete_prefix_only_removes_matching_kinds_of_the_run(self, store):
        if store.name is StoreName.DATABASE:
            _ensure_run("other-run")
        store.put(PROJECT, RID, runartifacts.step_kind("coverage"), b"cov")
        store.put(PROJECT, RID, runartifacts.step_kind("sarif"), b"sarif")
        store.put(PROJECT, RID, ArtifactKind.CHECKPOINT, b"ckpt")
        store.put(PROJECT, "other-run", runartifacts.step_kind("coverage"), b"other")
        assert store.delete_prefix(PROJECT, RID, runartifacts.STEP_KIND_PREFIX) == 2
        assert not store.exists(PROJECT, RID, runartifacts.step_kind("coverage"))
        assert not store.exists(PROJECT, RID, runartifacts.step_kind("sarif"))
        assert store.get(PROJECT, RID, ArtifactKind.CHECKPOINT) == b"ckpt"
        assert store.get(PROJECT, "other-run", runartifacts.step_kind("coverage")) == b"other"
        assert store.delete_prefix(PROJECT, RID, runartifacts.STEP_KIND_PREFIX) == 0

    def test_delete_prefix_rejects_invalid_prefix_and_ids(self, store):
        with pytest.raises(ArtifactStoreError):
            store.delete_prefix(PROJECT, RID, "step/")
        with pytest.raises(ArtifactStoreError):
            store.delete_prefix("../evil", RID, runartifacts.STEP_KIND_PREFIX)


class TestDirectoryStore:
    def test_configured_store_uses_directory_root(self, tmp_path):
        store = DirectoryStore(tmp_path / "artifacts")
        kind = ArtifactKind.WORKSPACE_BUNDLE
        store.put(PROJECT, RID, kind, b"x")
        assert (tmp_path / "artifacts" / PROJECT / f"{RID}.workspace-bundle").read_bytes() == b"x"

    def test_default_root_is_under_runs_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
        store = DirectoryStore()
        kind = ArtifactKind.WORKSPACE_BUNDLE
        store.put(PROJECT, RID, kind, b"x")
        expected = tmp_path / "runs" / PROJECT / f"{RID}.workspace-bundle"
        assert expected.read_bytes() == b"x"
        assert store.path(PROJECT, RID, kind) == expected

    def test_constructor_root_accepts_str(self, tmp_path):
        store = DirectoryStore(str(tmp_path))
        assert store.root == tmp_path
        store.put(PROJECT, RID, ArtifactKind.AGENT_STATE, b"state")
        assert store.get(PROJECT, RID, ArtifactKind.AGENT_STATE) == b"state"

    def test_path_escape_through_symlink_is_refused(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        root = tmp_path / "root"
        root.mkdir()
        (root / PROJECT).symlink_to(outside, target_is_directory=True)
        store = DirectoryStore(root)
        with pytest.raises(ArtifactStoreError):
            store.path(PROJECT, RID, ArtifactKind.WORKSPACE_BUNDLE)

    def test_delete_prefix_refuses_symlinked_project_dir(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        outside_file = outside / f"{RID}.step-coverage"
        outside_file.write_bytes(b"x")
        root = tmp_path / "root"
        root.mkdir()
        (root / PROJECT).symlink_to(outside, target_is_directory=True)
        store = DirectoryStore(root)
        with pytest.raises(ArtifactStoreError):
            store.delete_prefix(PROJECT, RID, runartifacts.STEP_KIND_PREFIX)
        assert outside_file.read_bytes() == b"x"

    def test_delete_prefix_skips_directories(self, tmp_path):
        store = DirectoryStore(tmp_path)
        (tmp_path / PROJECT).mkdir()
        (tmp_path / PROJECT / f"{RID}.step-dir").mkdir()
        assert store.delete_prefix(PROJECT, RID, runartifacts.STEP_KIND_PREFIX) == 0

    def test_get_directory_at_artifact_path_is_not_found(self, tmp_path):
        store = DirectoryStore(tmp_path)
        kind = ArtifactKind.WORKSPACE_BUNDLE
        store.path(PROJECT, RID, kind).mkdir(parents=True)
        with pytest.raises(ArtifactNotFound):
            store.get(PROJECT, RID, kind)
        assert not store.exists(PROJECT, RID, kind)

    def test_get_not_a_directory_is_not_found(self, tmp_path):
        store = DirectoryStore(tmp_path)
        (tmp_path / PROJECT).write_bytes(b"not a directory")
        with pytest.raises(ArtifactNotFound):
            store.get(PROJECT, RID, ArtifactKind.WORKSPACE_BUNDLE)

    def test_get_wraps_other_os_errors(self, tmp_path, monkeypatch):
        store = DirectoryStore(tmp_path)

        def denied(self):
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "read_bytes", denied)
        with pytest.raises(ArtifactStoreError) as excinfo:
            store.get(PROJECT, RID, ArtifactKind.WORKSPACE_BUNDLE)
        assert not isinstance(excinfo.value, ArtifactNotFound)

    def test_failed_write_cleans_up_temp_file(self, tmp_path, monkeypatch):
        store = DirectoryStore(tmp_path)
        kind = ArtifactKind.WORKSPACE_BUNDLE
        store.put(PROJECT, RID, kind, b"old")
        original = Path.replace

        def boom(self, target):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "replace", boom)
        with pytest.raises(ArtifactStoreError):
            store.put(PROJECT, RID, kind, b"new")
        monkeypatch.setattr(Path, "replace", original)
        assert store.get(PROJECT, RID, kind) == b"old"
        target = store.path(PROJECT, RID, kind)
        assert [p.name for p in target.parent.iterdir()] == [target.name]


class TestRegistryAndConfig:
    def test_directory_is_registered(self):
        assert StoreName.DIRECTORY.value == "directory"
        assert runartifacts.store_for("directory", {}).name is StoreName.DIRECTORY

    def test_unknown_store_is_typed_error(self):
        with pytest.raises(ArtifactStoreError, match="s3"):
            runartifacts.store_for("s3")
        with pytest.raises(ArtifactStoreError, match="s3"):
            runartifacts.configured_store({STORE_ENV: "s3"})

    def test_configured_store_defaults_to_runs_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
        store = configured_store({})
        assert isinstance(store, DirectoryStore) and store.root is None
        kind = ArtifactKind.WORKSPACE_BUNDLE
        assert store.path(PROJECT, RID, kind).is_relative_to(tmp_path)

    def test_configured_store_reads_env(self, tmp_path):
        root = tmp_path / "custom"
        store = configured_store({STORE_ENV: " Directory ", DIR_ENV: f" {root} "})
        assert isinstance(store, DirectoryStore) and store.root == root

    def test_kubernetes_defaults_to_database_and_checks_setup(self):
        k8s = {runartifacts.KUBERNETES_ENV: "10.0.0.1"}
        assert isinstance(configured_store(k8s), DatabaseStore)
        assert runartifacts.check_setup(k8s) == []
        warning = runartifacts.check_setup({**k8s, STORE_ENV: "directory"})
        assert len(warning) == 1 and "ReadWriteMany" in warning[0]
        with pytest.raises(ArtifactStoreError, match="ReadWriteMany"):
            runartifacts.check_setup({**k8s, STORE_ENV: "directory", config.LAUNCHER_ENV: "k8s"})
        assert runartifacts.check_setup({**k8s, STORE_ENV: "directory", DIR_ENV: "/shared"})
        assert isinstance(store_for("database"), DatabaseStore)
