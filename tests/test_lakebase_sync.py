from __future__ import annotations

import pytest

from tests.conftest import create_archive_database
from wikibricks.curation import get_or_create_replica_id
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.postgres_store import PostgresStore
from wikibricks.remote.lakebase import (
    LakebaseTarget,
    build_batch,
    sync_to_archive,
)
from wikibricks.storage.sqlite_store import SQLiteStore


def test_lakebase_adapter_is_optional_and_lazy():
    from wikibricks.remote.lakebase import LakebaseTarget

    target = LakebaseTarget(
        "project",
        "production",
        "primary",
        "wikibricks",
        "profile",
    )

    assert target.database == "wikibricks"


@pytest.fixture(scope="module")
def archive_url(postgres_url: str) -> str:
    return create_archive_database(postgres_url, "wikibricks_archive_sync_test")


def _seed_local(store: SQLiteStore) -> None:
    store.migrate()
    store.write_page(
        "topics/monthly-archive",
        "Monthly archive",
        {"summary": "remote", "body": "copy this page"},
    )
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="archive-session",
            user_id="u",
            agent="codex",
            events=[SessionEvent("0", "tool_result", "large session content")],
        )
    )


def test_batch_manifest_is_deterministic_and_references_immutable_rows(
    tmp_path,
):
    store = SQLiteStore(tmp_path / "local.db")
    store.migrate()
    store.write_page(
        "topics/monthly-archive",
        "Monthly archive",
        {"summary": "remote", "body": "copy this page"},
    )
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="archive-session",
            user_id="u",
            agent="codex",
            events=[SessionEvent("0", "tool_result", "large session content")],
        )
    )
    replica_id = get_or_create_replica_id(store)

    first = build_batch(store, limit=100)
    second = build_batch(store, limit=100)

    assert first.manifest == second.manifest
    assert first.manifest["replica_id"] == str(replica_id)
    assert first.manifest["event_count"] == 2
    assert len(first.manifest["digest"]) == 64
    assert {event.entity_kind for event in first.events} == {
        "page_version",
        "session_event_version",
    }
    assert {event.replica_id for event in first.events} == {replica_id}
    assert all("payload" not in row for row in store.pending_outbox())


def test_retry_after_remote_commit_is_idempotent_and_acknowledges_locally(
    tmp_path,
    archive_url: str,
):
    local = SQLiteStore(tmp_path / "retry.db")
    remote = PostgresStore(archive_url)
    _seed_local(local)
    remote.migrate()
    remote.clear_all()

    def fail(stage: str) -> None:
        if stage == "after_remote_commit":
            raise RuntimeError("simulated disconnect")

    with pytest.raises(RuntimeError, match="simulated disconnect"):
        sync_to_archive(local, archive_url, failpoint=fail)
    assert local.outbox_count() == 2

    result = sync_to_archive(local, archive_url)
    repeated = sync_to_archive(local, archive_url)

    assert result["acknowledged"] == 2
    assert repeated == {"status": "idle", "acknowledged": 0}
    assert local.outbox_count() == 0
    with remote.connection() as conn:
        assert conn.execute("SELECT count(*) FROM archive_batches").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM archive_events").fetchone()[0] == 2
        batch_replica = conn.execute(
            "SELECT replica_id FROM archive_batches"
        ).fetchone()[0]
        event_replicas = {
            row[0] for row in conn.execute("SELECT replica_id FROM archive_events")
        }
    assert batch_replica == get_or_create_replica_id(local)
    assert event_replicas == {batch_replica}


def test_drain_stops_at_the_batch_bound_and_can_resume(
    tmp_path,
    archive_url: str,
):
    local = SQLiteStore(tmp_path / "drain.db")
    remote = PostgresStore(archive_url)
    local.migrate()
    remote.migrate()
    remote.clear_all()
    for number in range(5):
        local.write_page(
            f"topics/drain-{number}",
            f"Drain {number}",
            {"summary": "bounded drain", "body": str(number)},
        )

    partial = sync_to_archive(
        local,
        archive_url,
        limit=2,
        drain=True,
        max_batches=2,
    )
    resumed = sync_to_archive(
        local,
        archive_url,
        limit=2,
        drain=True,
        max_batches=2,
    )

    assert partial == {
        "status": "partial",
        "batches": 2,
        "acknowledged": 4,
        "remaining": 1,
    }
    assert resumed == {
        "status": "drained",
        "batches": 1,
        "acknowledged": 1,
        "remaining": 0,
    }
    with remote.connection() as conn:
        assert conn.execute("SELECT count(*) FROM archive_batches").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM archive_events").fetchone()[0] == 5


def test_lakebase_target_requires_an_explicit_profile_before_sdk_use():
    target = LakebaseTarget(
        project="wikibricks",
        branch="production",
        endpoint="primary",
        database="wikibricks",
        profile=None,
    )

    with pytest.raises(ValueError, match="Databricks profile is required"):
        target.fresh_database_url()


def test_sqlite_outbox_pending_isolates_assigned_batch_across_new_writes_and_limits(
    tmp_path,
):
    from uuid import UUID

    store = SQLiteStore(tmp_path / "batch-isolation.db")
    store.migrate()
    for index in range(3):
        store.write_page(
            f"topics/item-{index}",
            f"Item {index}",
            {"summary": "s", "body": f"body-{index}"},
        )

    first = build_batch(store, limit=2)
    assert first is not None
    assert first.manifest["event_count"] == 2

    # Write a new page after batch assignment; retrying with smaller or larger limits
    # must return the exact assigned batch without mixing in new rows or corrupting digest.
    store.write_page("topics/item-3", "Item 3", {"summary": "s", "body": "body-3"})

    for retry_limit in (1, 2, 10):
        pending = store.pending_outbox(limit=retry_limit)
        assert len(pending) == 2
        assert {row["batch_id"] for row in pending} == {first.manifest["batch_id"]}
        retried = build_batch(store, limit=retry_limit)
        assert retried is not None
        assert retried.manifest == first.manifest

    assert store.acknowledge_outbox_batch(UUID(first.manifest["batch_id"])) == 2
    remaining = store.pending_outbox(limit=10)
    assert len(remaining) == 2
    assert all(row["batch_id"] is None for row in remaining)
    assert len(store.pending_outbox(limit=1)) == 1


def test_sync_reports_a_retired_page_once(tmp_path, archive_url: str):
    local = SQLiteStore(tmp_path / "retired.db")
    remote = PostgresStore(archive_url)
    _seed_local(local)
    remote.migrate()
    remote.clear_all()
    sync_to_archive(local, archive_url)
    with local.connection(write=True) as conn:
        conn.execute("UPDATE pages SET status = 'superseded' WHERE path = 'topics/monthly-archive'")

    assert sync_to_archive(local, archive_url)["acknowledged"] == 1
    assert sync_to_archive(local, archive_url) == {"status": "idle", "acknowledged": 0}
    with remote.connection() as conn:
        rows = conn.execute("SELECT payload FROM archive_events WHERE entity_kind = 'page_retired'").fetchall()
    assert rows == [({"path": "topics/monthly-archive"},)]
