"""Branch-scoped artifact namespace (issue #1128): latest per key, isolation, age limit, both adapters."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from test_artifacts_contract import PROJECT, RID

from fabrikant import runartifacts
from fabrikant.runstore import STORE

KIND = runartifacts.step_kind("coverage")


def _ensure_run(run_id: str = RID, project: str = PROJECT) -> None:
    if STORE.get_record(run_id, project) is None:
        STORE.create(
            project, run_id, {"id": run_id, "loop": "l", "status": "running", "started": "2026-12-17T00:00:00+00:00"}
        )


@pytest.fixture(params=list(runartifacts.StoreName), ids=[name.value for name in runartifacts.StoreName])
def store(request, tmp_path, monkeypatch):
    monkeypatch.setenv(runartifacts.STORE_ENV, request.param.value)
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "artifacts"))
    resolved = runartifacts.configured_store()
    if resolved.name is runartifacts.StoreName.DATABASE:
        _ensure_run()
    return resolved


def _age_database_entry(project: str, branch: str, kind: str, age_days: int) -> None:
    from sqlalchemy import text

    from fabrikant.runs.store import sql_store

    old = (runartifacts.config.utcnow() - timedelta(days=age_days)).isoformat()
    with sql_store().write_tx() as conn:
        conn.execute(
            text(
                "UPDATE run_artifact_branch_chunks SET created_at = :created "
                "WHERE project = :project AND branch = :branch AND kind = :kind"
            ),
            {"created": old, "project": project, "branch": branch, "kind": kind},
        )


def test_branch_roundtrip_replaces_and_isolates_keys(store):
    store.put_branch(PROJECT, "fix/1", KIND, b"first")
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"first"
    store.put_branch(PROJECT, "fix/1", KIND, b"second")
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"second"
    assert store.exists_branch(PROJECT, "fix/1", KIND)
    store.put_branch(PROJECT, "fix/2", KIND, b"other-branch")
    store.put_branch("other", "fix/1", KIND, b"other-project")
    store.put_branch(PROJECT, "fix/1", runartifacts.step_kind("sarif"), b"other-kind")
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"second"
    assert store.get_branch(PROJECT, "fix/2", KIND) == b"other-branch"
    assert store.get_branch("other", "fix/1", KIND) == b"other-project"
    assert store.get_branch(PROJECT, "fix/1", runartifacts.step_kind("sarif")) == b"other-kind"


def test_branch_delete_and_missing(store):
    store.delete_branch(PROJECT, "fix/1", KIND)
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get_branch(PROJECT, "fix/1", KIND)
    assert not store.exists_branch(PROJECT, "fix/1", KIND)
    store.put_branch(PROJECT, "fix/1", KIND, b"x")
    store.delete_branch(PROJECT, "fix/1", KIND)
    assert not store.exists_branch(PROJECT, "fix/1", KIND)


@pytest.mark.parametrize("branch", ["", "../evil", "bad branch", "x\x00y"])
def test_branch_rejects_invalid_branch_and_project(store, branch):
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put_branch(PROJECT, branch, KIND, b"x")
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put_branch("../evil", "fix/1", KIND, b"x")


def test_branch_rejects_invalid_kind_and_size(store, monkeypatch):
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put_branch(PROJECT, "fix/1", "not-a-kind", b"x")
    monkeypatch.setattr(runartifacts, "MAX_BYTES", 2)
    with pytest.raises(runartifacts.ArtifactTooLarge):
        store.put_branch(PROJECT, "fix/1", KIND, b"123")


def test_branch_entry_aged_out_reads_absent_and_is_removed(store, tmp_path):
    store.put_branch(PROJECT, "fix/1", KIND, b"old")
    if store.name is runartifacts.StoreName.DIRECTORY:
        path = store.branch_path(PROJECT, "fix/1", KIND)
        old = (runartifacts.config.utcnow() - timedelta(days=runartifacts.BRANCH_ARTIFACT_MAX_AGE_DAYS + 1)).timestamp()
        os.utime(path, (old, old))
    else:
        _age_database_entry(PROJECT, "fix/1", KIND, runartifacts.BRANCH_ARTIFACT_MAX_AGE_DAYS + 1)
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get_branch(PROJECT, "fix/1", KIND)
    assert not store.exists_branch(PROJECT, "fix/1", KIND)
    if store.name is runartifacts.StoreName.DIRECTORY:
        assert not store.branch_path(PROJECT, "fix/1", KIND).exists()


def test_branch_fresh_entry_stays_readable(store):
    store.put_branch(PROJECT, "fix/1", KIND, b"fresh")
    assert store.exists_branch(PROJECT, "fix/1", KIND)
    store.delete_branch(PROJECT, "fix/1", KIND)


def test_branch_latest_producer_wins_by_created_at(store):
    now = runartifacts.config.utcnow()
    store.put_branch(PROJECT, "fix/1", KIND, b"new", created_at=now)
    store.put_branch(PROJECT, "fix/1", KIND, b"old", created_at=now - timedelta(hours=1))
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"new"
    store.put_branch(PROJECT, "fix/1", KIND, b"newer", created_at=now + timedelta(seconds=1))
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"newer"


def test_branch_ttl_counts_from_producer_time(store):
    old = runartifacts.config.utcnow() - timedelta(days=runartifacts.BRANCH_ARTIFACT_MAX_AGE_DAYS + 1)
    store.put_branch(PROJECT, "fix/1", KIND, b"old", created_at=old)
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get_branch(PROJECT, "fix/1", KIND)


def test_database_expiry_delete_keeps_newer_entry(store):
    if store.name is not runartifacts.StoreName.DATABASE:
        pytest.skip("database adapter only")
    from fabrikant.runs.store import sql_store

    store.put_branch(PROJECT, "fix/1", KIND, b"old")
    observed = sql_store().artifact_branch_get(PROJECT, "fix/1", KIND)
    assert observed is not None
    store.put_branch(PROJECT, "fix/1", KIND, b"new", created_at=runartifacts.config.utcnow() + timedelta(seconds=1))
    sql_store().artifact_branch_delete(PROJECT, "fix/1", KIND, observed[1])
    assert store.get_branch(PROJECT, "fix/1", KIND) == b"new"


def test_directory_branch_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / PROJECT).symlink_to(outside, target_is_directory=True)
    store = runartifacts.DirectoryStore(root)
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put_branch(PROJECT, "fix/1", KIND, b"x")


def test_database_corrupt_timestamp_reads_absent(store):
    if store.name is not runartifacts.StoreName.DATABASE:
        pytest.skip("database adapter only")
    store.put_branch(PROJECT, "fix/1", KIND, b"x")
    from sqlalchemy import text

    from fabrikant.runs.store import sql_store

    with sql_store().write_tx() as conn:
        conn.execute(
            text("UPDATE run_artifact_branch_chunks SET created_at = 'not-a-date' WHERE project = :p"),
            {"p": PROJECT},
        )
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get_branch(PROJECT, "fix/1", KIND)


def test_list_prefix_returns_matching_artifact_payloads(store):
    if store.name is runartifacts.StoreName.DATABASE:
        _ensure_run()
    store.put(PROJECT, RID, KIND, b"cov")
    store.put(PROJECT, RID, runartifacts.ArtifactKind.CHECKPOINT, b"ckpt")
    assert store.list_prefix(PROJECT, RID, runartifacts.STEP_KIND_PREFIX) == [(KIND, b"cov")]
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.list_prefix(PROJECT, RID, "step/")
