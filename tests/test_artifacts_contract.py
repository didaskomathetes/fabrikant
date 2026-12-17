"""Run artifacts port (#141.1): contract tests parametrized over the registered adapters.

Every adapter must store/fetch/delete whole artifacts, enforce the size limit, report a missing
artifact as a typed error, and stay safe under concurrent writers to the same run.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fabrikant import config
from fabrikant.artifacts import (
    ADAPTERS,
    DEFAULT_STORE,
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
    DirectoryStore,
    configured_store,
    create_store,
    known_adapters,
    port,
)

PROJECT = "demo"
RID = "20261217T000000Z-art-ifacts"


def _ref(kind: ArtifactKind = ArtifactKind.WORKSPACE_BUNDLE, run_id: str = RID) -> ArtifactRef:
    return ArtifactRef(PROJECT, run_id, kind)


@pytest.fixture(params=known_adapters())
def store(request, tmp_path, monkeypatch) -> ArtifactStore:
    """Each registered adapter, configured through the environment like an installation."""
    root = tmp_path / "artifacts"
    monkeypatch.setenv(STORE_ENV, request.param)
    monkeypatch.setenv(DIR_ENV, str(root))
    return configured_store()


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
            (ArtifactKind.WORKSPACE_BUNDLE, b"bundle-bytes"),
            (ArtifactKind.AGENT_STATE, AgentState(("s1",), ("c1",)).to_bytes()),
        ):
            ref = _ref(kind)
            assert not store.exists(ref)
            store.put(Artifact(ref, data))
            assert store.exists(ref)
            got = store.get(ref)
            assert got.ref == ref and got.data == data and got.size == len(data)
            store.delete(ref)
            assert not store.exists(ref)
            with pytest.raises(ArtifactNotFound):
                store.get(ref)

    def test_put_replaces_and_delete_is_idempotent(self, store):
        ref = _ref(ArtifactKind.AGENT_STATE)
        store.put(Artifact(ref, b"first"))
        store.put(Artifact(ref, b"second"))
        assert store.get(ref).data == b"second"
        store.delete(ref)
        store.delete(ref)  # deleting a missing artifact is no error

    def test_missing_artifact_is_typed_error(self, store):
        with pytest.raises(ArtifactNotFound) as excinfo:
            store.get(_ref())
        assert isinstance(excinfo.value, ArtifactStoreError)
        assert RID in str(excinfo.value)

    def test_size_limit(self, store, monkeypatch):
        ref = _ref()
        monkeypatch.setattr(port, "MAX_BYTES", 5)
        store.put(Artifact(ref, b"12345"))  # exactly at the limit
        with pytest.raises(ArtifactTooLarge):
            store.put(Artifact(ref, b"123456"))
        assert store.get(ref).data == b"12345"  # rejected write left the old version intact

    def test_artifacts_are_isolated_by_project_run_and_kind(self, store):
        a = ArtifactRef("p1", RID, ArtifactKind.WORKSPACE_BUNDLE)
        b = ArtifactRef("p1", RID, ArtifactKind.AGENT_STATE)
        c = ArtifactRef("p1", "other-run", ArtifactKind.WORKSPACE_BUNDLE)
        d = ArtifactRef("p2", RID, ArtifactKind.WORKSPACE_BUNDLE)
        for i, ref in enumerate((a, b, c, d)):
            store.put(Artifact(ref, bytes([i])))
        for i, ref in enumerate((a, b, c, d)):
            assert store.get(ref).data == bytes([i])

    def test_concurrent_writers_same_run_are_safe(self, store):
        ref = _ref()
        payloads = [f"payload-{i}-".encode() * 200 for i in range(8)]
        start = threading.Barrier(len(payloads) + 2)
        seen: list[bytes] = []
        errors: list[BaseException] = []

        def write(payload: bytes) -> None:
            try:
                start.wait(timeout=5)
                for _ in range(10):
                    store.put(Artifact(ref, payload))
            except BaseException as exc:  # pragma: no cover - surfaces in the assertion below
                errors.append(exc)

        def read() -> None:
            try:
                start.wait(timeout=5)
                for _ in range(40):
                    if store.exists(ref):
                        seen.append(store.get(ref).data)
            except BaseException as exc:  # pragma: no cover - surfaces in the assertion below
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=len(payloads) + 2) as pool:
            futures = [pool.submit(write, p) for p in payloads]
            futures += [pool.submit(read) for _ in range(2)]
            for future in futures:
                future.result()
        assert errors == []
        assert all(data in payloads for data in seen)  # no partial/torn artifacts
        assert store.get(ref).data in payloads

    def test_concurrent_writers_different_kinds(self, store):
        refs = [
            ArtifactRef(PROJECT, RID, ArtifactKind.WORKSPACE_BUNDLE),
            ArtifactRef(PROJECT, RID, ArtifactKind.AGENT_STATE),
        ]
        barrier = threading.Barrier(len(refs))

        def write(ref: ArtifactRef) -> None:
            barrier.wait(timeout=5)
            store.put(Artifact(ref, ref.kind.value.encode()))

        with ThreadPoolExecutor(max_workers=len(refs)) as pool:
            list(pool.map(write, refs))
        for ref in refs:
            assert store.get(ref).data == ref.kind.value.encode()


class TestDirectoryStore:
    def test_configured_store_uses_directory_root(self, store, tmp_path):
        assert isinstance(store, DirectoryStore)
        ref = _ref()
        store.put(Artifact(ref, b"x"))
        assert (tmp_path / "artifacts" / PROJECT / f"{RID}.workspace-bundle").read_bytes() == b"x"

    def test_default_root_is_under_runs_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
        store = DirectoryStore()
        ref = _ref()
        store.put(Artifact(ref, b"x"))
        expected = tmp_path / "runs" / "artifacts" / PROJECT / f"{RID}.workspace-bundle"
        assert expected.read_bytes() == b"x"
        assert store.path(ref) == expected

    def test_constructor_root_accepts_str_and_max_bytes(self, tmp_path):
        store = DirectoryStore(str(tmp_path), max_bytes=2)
        ref = _ref()
        store.put(Artifact(ref, b"ab"))
        with pytest.raises(ArtifactTooLarge):
            store.put(Artifact(ref, b"abc"))

    def test_path_escape_through_symlink_is_refused(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        root = tmp_path / "root"
        root.mkdir()
        (root / PROJECT).symlink_to(outside, target_is_directory=True)
        store = DirectoryStore(root)
        with pytest.raises(ArtifactStoreError):
            store.path(_ref())

    def test_get_directory_at_artifact_path_is_not_found(self, tmp_path):
        store = DirectoryStore(tmp_path)
        target = store.path(_ref())
        target.mkdir(parents=True)
        with pytest.raises(ArtifactNotFound):
            store.get(_ref())
        assert not store.exists(_ref())

    def test_failed_write_cleans_up_temp_file(self, tmp_path, monkeypatch):
        store = DirectoryStore(tmp_path)
        ref = _ref()
        store.put(Artifact(ref, b"old"))
        original = Path.replace

        def boom(self, target):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "replace", boom)
        with pytest.raises(OSError):
            store.put(Artifact(ref, b"new"))
        monkeypatch.setattr(Path, "replace", original)
        assert store.get(ref).data == b"old"
        assert [p.name for p in store.path(ref).parent.iterdir()] == [store.path(ref).name]


class TestRegistryAndConfig:
    def test_directory_is_registered(self):
        assert DEFAULT_STORE == "directory"
        assert ADAPTERS[DEFAULT_STORE] is DirectoryStore
        assert known_adapters() == ["directory"]

    def test_create_store_by_name_and_kwargs(self, tmp_path):
        store = create_store("directory", root=tmp_path, max_bytes=1)
        assert isinstance(store, DirectoryStore) and store.root == tmp_path
        assert store.max_bytes == 1

    def test_unknown_store_is_typed_error(self):
        with pytest.raises(ArtifactStoreError, match="s3"):
            create_store("s3")

    def test_configured_store_defaults_to_runs_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
        store = configured_store({})
        assert isinstance(store, DirectoryStore) and store.root is None
        assert store.path(_ref()).is_relative_to(tmp_path / "artifacts")

    def test_configured_store_reads_env(self, tmp_path):
        root = tmp_path / "custom"
        store = configured_store({STORE_ENV: " Directory ", DIR_ENV: f" {root} "})
        assert isinstance(store, DirectoryStore) and store.root == root
        assert store.max_bytes is None

    def test_config_helper(self):
        assert config.configured_artifacts_store({}) == "directory"
        assert config.configured_artifacts_store({config.ARTIFACTS_ENV: " DIRECTORY "}) == "directory"
        assert config.configured_artifacts_store() == "directory"
