from __future__ import annotations

import gzip
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from wikibricks import WikiClient
from wikibricks.curation_sync import (
    build_manifest,
    create_patch,
    get_or_create_replica_id,
    publish_manifest,
)
from wikibricks.maintenance import (
    backup_database,
    check_database,
    curate_database,
    database_fingerprint,
    initialize_database,
    restore_database,
    vacuum_database,
)
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.postgres_store import PostgresStore
from wikibricks.storage.sqlite_store import SQLiteStore, clear_search_index


def _populate_store(database_path: Path) -> SQLiteStore:
    store = SQLiteStore(database_path)
    store.migrate()
    store.write_page(
        "topics/backup",
        "Backup",
        {"summary": "durable", "body": "compact backup marker"},
    )
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id="backup-round-trip",
            user_id="user",
            events=[
                SessionEvent("0", "user", "first compact backup event"),
                SessionEvent("1", "assistant", "second compact backup event"),
                SessionEvent("2", "tool_result", "third compact backup event"),
            ],
        )
    )
    return store


def _row_counts(database_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    with closing(sqlite3.connect(database_path)) as conn:
        return {
            table: int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def test_sqlite_online_backup_restores_a_consistent_database(tmp_path: Path):
    source = tmp_path / "source.db"
    restored = tmp_path / "restored.db"
    client = WikiClient(source)
    client.write_page(
        "topics/backup",
        "Backup",
        {"summary": "safe", "body": "copy"},
    )

    backup = backup_database(source, tmp_path / "backup.db")
    restore_database(backup, restored)

    assert WikiClient(restored).read_page("topics/backup")["content"]["body"] == "copy"
    assert check_database(restored)["ok"] is True


def test_sqlite_backup_replaces_non_sqlite_destination(tmp_path: Path):
    source = tmp_path / "source.db"
    destination = tmp_path / "backup.db"
    _populate_store(source)
    destination.write_bytes(b"PGDMP")

    backup_database(source, destination)

    with closing(sqlite3.connect(destination)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_sqlite_backup_failure_preserves_destination(tmp_path: Path, monkeypatch):
    source = tmp_path / "source.db"
    destination = tmp_path / "backup.db"
    _populate_store(source)
    backup_database(source, destination)
    original = destination.read_bytes()

    monkeypatch.setattr(SQLiteStore, "migrate", lambda self: None)

    @contextmanager
    def failing_connection(self, write: bool = False):
        class FailingSource:
            def backup(self, destination, **kwargs):
                raise RuntimeError("backup failed midway")

        yield FailingSource()

    monkeypatch.setattr(SQLiteStore, "connection", failing_connection)
    with pytest.raises(RuntimeError, match="backup failed midway"):
        backup_database(source, destination)

    assert destination.read_bytes() == original
    assert not list(tmp_path.glob(".backup.db.*"))


def test_sqlite_gzip_backup_round_trip_and_repair_search(tmp_path: Path):
    source = tmp_path / "source.db"
    compressed = tmp_path / "x.db.gz"
    plain = tmp_path / "plain.db"
    restored = tmp_path / "new-dir" / "restored.db"
    store = _populate_store(source)
    expected_counts = _row_counts(
        source,
        (
            "pages",
            "page_versions",
            "sessions",
            "session_events",
            "session_event_versions",
        ),
    )

    backup_database(source, compressed)
    backup_database(source, plain)

    assert compressed.read_bytes()[:2] == b"\x1f\x8b"
    assert compressed.stat().st_size < plain.stat().st_size
    extracted = tmp_path / "extracted.db"
    with gzip.open(compressed, "rb") as source_handle:
        extracted.write_bytes(source_handle.read())
    derived_tables = (
        "page_chunks",
        "page_fts_docsize",
        "session_chunks",
        "session_fts_docsize",
    )
    assert not any(_row_counts(extracted, (table,))[table] for table in derived_tables)

    restore_database(compressed, restored)
    restored_counts = _row_counts(
        restored,
        (
            "pages",
            "page_versions",
            "sessions",
            "session_events",
            "session_event_versions",
        ),
    )
    client = WikiClient(restored)
    assert client.search("compact backup marker")[0]["path"] == "topics/backup"
    third_hits = client.search("third compact backup event")
    assert third_hits[0]["path"] == "topics/backup"
    assert third_hits[-1]["page_type"] == "session"
    assert check_database(restored)["ok"] is True
    assert restored_counts == expected_counts
    assert store.search("third compact backup event")[0]["path"] == "topics/backup"
    assert store.search("third compact backup event")[-1]["page_type"] == "session"


def test_sqlite_plain_backup_round_trip(tmp_path: Path):
    source = tmp_path / "source.db"
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    store = _populate_store(source)

    backup_database(source, backup)
    restore_database(backup, restored)

    assert WikiClient(restored).read_page("topics/backup")["content"]["body"] == "compact backup marker"
    assert check_database(restored)["ok"] is True
    assert store.search("compact backup marker")[0]["path"] == "topics/backup"


def test_sqlite_curation_repairs_search_and_reports_hygiene(tmp_path: Path):
    database_path = tmp_path / "memory.db"
    store = SQLiteStore(database_path)
    store.migrate()
    content = {"summary": "same", "body": "shared exact content"}
    store.write_page("topics/duplicate-a", "Duplicate", content)
    store.write_page("topics/duplicate-b", "Duplicate", content)
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="repair-search",
            user_id="u",
            events=[SessionEvent("0", "tool_result", "search chunk repair marker")],
        )
    )
    with store.connection(write=True) as conn:
        clear_search_index(conn, "page")
        clear_search_index(conn, "session")

    result = curate_database(database_path)

    assert result["ok"] is True
    assert result["repaired_page_search_versions"] == 2
    assert result["repaired_session_search_versions"] == 1
    assert result["duplicate_page_groups"][0]["count"] == 2
    assert WikiClient(database_path).search("repair marker")[0]["page_type"] == "session"


def test_sqlite_curation_reports_pages_without_a_card_or_key_points(tmp_path: Path):
    database_path = tmp_path / "memory.db"
    store = SQLiteStore(database_path)
    store.migrate()
    long_body = "Detail. " * 150
    store.write_page("topics/long-summary", "Long summary", {"summary": "x" * 281, "body": "short"})
    store.write_page("topics/no-key-points", "No key points", {"summary": "card", "body": long_body})
    store.write_page(
        "topics/digested",
        "Digested",
        {"summary": "card", "body": "## Key points\n\n- one\n- two\n- three\n\n" + long_body},
    )
    store.write_page("topics/short", "Short", {"summary": "card", "body": "A short page."})
    store.write_page("topics/no-summary", "No summary", {"summary": " ", "body": "A short page."})

    result = curate_database(database_path)

    assert sorted(result["undigested_pages"], key=lambda page: page["path"]) == [
        {"path": "topics/long-summary", "problems": ["summary_too_long"]},
        {"path": "topics/no-key-points", "problems": ["no_key_points"]},
        {"path": "topics/no-summary", "problems": ["summary_missing"]},
    ]


def test_sqlite_search_repair_takes_the_write_lock_only_to_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Rebuilding the session index held the write lock for minutes, and the daily import failed.
    database_path = tmp_path / "memory.db"
    store = _populate_store(database_path)
    statements: list[str] = []
    connection = SQLiteStore.connection

    @contextmanager
    def traced(self, *args, **kwargs):
        with connection(self, *args, **kwargs) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(SQLiteStore, "connection", traced)
    assert store.repair_search_indexes() == (0, 0)
    assert "BEGIN IMMEDIATE" not in statements

    with store.connection(write=True) as conn:
        conn.execute("INSERT INTO session_fts(session_fts) VALUES ('delete-all')")
    curate_database(database_path)
    assert [hit["page_type"] for hit in WikiClient(database_path).search("second")] == ["session"]


def _database_url(base_url: str, database: str) -> str:
    params = conninfo_to_dict(base_url)
    params["dbname"] = database
    return make_conninfo(**params)


def test_initialize_creates_a_dedicated_database(postgres_url: str):
    target = _database_url(postgres_url, "wikibricks_init_test")

    created = initialize_database(target)
    repeated = initialize_database(target)

    assert created is True
    assert repeated is False
    assert check_database(target)["ok"] is True


def test_backup_restore_preserves_all_local_content(
    postgres_url: str,
    tmp_path: Path,
):
    store = PostgresStore(postgres_url)
    store.migrate()
    store.clear_all()
    store.write_page(
        "topics/backup",
        "Backup",
        {"summary": "durable", "body": "restore me"},
    )
    patch = create_patch(
        operation="create_page",
        path="topics/restored-patch",
        proposal={
            "title": "Restored patch",
            "page_type": "concept",
            "content": {"summary": "Restored patch", "body": "pending"},
            "content_text": "Restored patch pending",
            "tags": [],
            "source_ids": ["session:backup"],
            "parent_id": None,
            "chunk_index": None,
        },
        evidence_ids=["session:backup"],
        reason="Verify pending curation state survives restore.",
    )
    publish_manifest(
        store,
        build_manifest(
            replica_id=get_or_create_replica_id(store),
            input_watermark=1,
            patches=[patch],
        ),
    )
    before = database_fingerprint(postgres_url)
    backup = tmp_path / "wikibricks.dump"

    backup_database(postgres_url, backup)
    restored_url = _database_url(postgres_url, "wikibricks_restore_test")
    restore_database(backup, restored_url)
    after = database_fingerprint(restored_url)

    assert backup.stat().st_size > 0
    assert after == before
    assert after["curation_runs"]["count"] == 1
    assert after["curation_patches"]["count"] == 1
    assert PostgresStore(restored_url).read_page("topics/backup")["content"]["body"] == "restore me"


def test_check_and_vacuum_report_a_healthy_database(postgres_url: str):
    store = PostgresStore(postgres_url)
    store.migrate()

    report = check_database(postgres_url)
    vacuum_database(postgres_url)

    assert report["ok"] is True
    assert report["pg_trgm"] is True
    assert report["broken_page_pointers"] == 0
    assert report["broken_session_pointers"] == 0


def test_local_curation_repairs_search_and_reports_wiki_hygiene(postgres_url: str):
    store = PostgresStore(postgres_url)
    store.migrate()
    store.clear_all()
    content = {"summary": "same", "body": "shared exact content"}
    store.write_page("topics/duplicate-a", "Duplicate", content)
    store.write_page("topics/duplicate-b", "Duplicate", content)
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id="repair-search",
            user_id="u",
            events=[SessionEvent("0", "tool_result", "search chunk repair marker")],
        )
    )
    with store.connection() as conn, conn.transaction():
        conn.execute("DELETE FROM page_search_chunks")
        conn.execute("DELETE FROM session_search_chunks")

    first = curate_database(postgres_url)
    second = curate_database(postgres_url)

    assert first["repaired_page_search_versions"] == 2
    assert first["repaired_session_search_versions"] == 1
    assert first["duplicate_page_groups"] == [
        {"paths": ["topics/duplicate-a", "topics/duplicate-b"], "count": 2}
    ]
    assert set(first["orphan_pages"]) == {"topics/duplicate-a", "topics/duplicate-b"}
    assert first["undigested_pages"] == []
    assert second["repaired_page_search_versions"] == 0
    assert second["repaired_session_search_versions"] == 0
    assert len(store.history("_meta/index")) == 1
    index_body = store.read_page("_meta/index")["content"]["body"]
    assert "topics/duplicate-a" in index_body
    assert "test-harness-sessions/" not in index_body
    assert store.search("search chunk repair marker")[0]["page_type"] == "session"


def test_local_curation_prunes_only_old_fully_archived_sessions(postgres_url: str):
    store = PostgresStore(postgres_url)
    store.migrate()
    store.clear_all()
    for external_id in ("archived", "pending"):
        store.ingest_session(
            SessionRecord(
                harness="test-harness",
                external_id=external_id,
                user_id="u",
                events=[SessionEvent("0", "user", external_id)],
            )
        )
    with store.connection() as conn, conn.transaction():
        conn.execute("UPDATE sessions SET updated_at = now() - interval '90 days'")
        conn.execute(
            "UPDATE sync_outbox SET acknowledged_at = now() "
            "WHERE entity_kind = 'session_event_version' AND version_id IN ("
            "SELECT v.version_id FROM session_event_versions v "
            "JOIN session_events e ON e.event_id = v.event_id "
            "JOIN sessions s ON s.session_id = e.session_id "
            "WHERE s.external_id = 'archived')"
        )

    result = curate_database(
        postgres_url,
        prune_archived_sessions_after_days=30,
    )

    assert result["pruned_sessions"] == 1
    assert store.read_page("test-harness-sessions/u/1970/01/01/archived") is None
    assert store.read_page("test-harness-sessions/u/1970/01/01/pending") is not None


def test_sqlite_curation_prunes_only_old_fully_archived_sessions_and_cleans_fts(
    tmp_path: Path,
):
    from datetime import datetime, timedelta, timezone

    database_path = tmp_path / "prune.db"
    store = SQLiteStore(database_path)
    store.migrate()
    for external_id in ("archived-old", "pending-old", "archived-recent"):
        store.ingest_session(
            SessionRecord(
                harness="test-harness",
                external_id=external_id,
                user_id="u",
                events=[SessionEvent("0", "user", f"unique marker {external_id}")],
            )
        )
    old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    now_ts = datetime.now(timezone.utc).isoformat()
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE external_id IN ('archived-old', 'pending-old')",
            (old_ts,),
        )
        conn.execute(
            "UPDATE sync_outbox SET acknowledged_at = ? "
            "WHERE entity_kind = 'session_event_version' AND version_id IN ("
            "SELECT v.version_id FROM session_event_versions v "
            "JOIN session_events e ON e.event_id = v.event_id "
            "JOIN sessions s ON s.session_id = e.session_id "
            "WHERE s.external_id IN ('archived-old', 'archived-recent'))",
            (now_ts,),
        )

    result = curate_database(database_path, prune_archived_sessions_after_days=30)

    assert result["pruned_sessions"] == 1
    assert store.read_page("test-harness-sessions/u/1970/01/01/archived-old") is None
    assert store.read_page("test-harness-sessions/u/1970/01/01/pending-old") is not None
    assert store.read_page("test-harness-sessions/u/1970/01/01/archived-recent") is not None
    assert store.search("archived-old") == []
    with store.connection() as conn:
        chunks = conn.execute("SELECT count(*) FROM session_chunks").fetchone()[0]
        fts = conn.execute("SELECT count(*) FROM session_fts_docsize").fetchone()[0]
        # The pruned words are gone from the index itself, not only filtered from the results.
        archived = conn.execute(
            "SELECT count(*) FROM session_fts WHERE session_fts MATCH 'old'"
        ).fetchone()[0]
    assert chunks == fts == 2
    assert archived == 1


def test_meta_prefix_like_escapes_underscore_in_curate_digest_and_browse(
    tmp_path: Path,
):
    from wikibricks.browse import route

    database_path = tmp_path / "underscore.db"
    store = SQLiteStore(database_path)
    store.migrate()
    store.write_page("xmeta/real", "XMeta Real", {"summary": " ", "body": "real page"})

    result = curate_database(database_path)

    assert "xmeta/real" in result["orphan_pages"]
    assert "_meta/index" not in result["orphan_pages"]
    assert any(item["path"] == "xmeta/real" for item in result["undigested_pages"])
    status, html = route(database_path, "/", {})
    assert status == 200
    assert "xmeta/real" in html
    assert "1 pages" in html


def test_sqlite_restore_removes_stale_wal_and_shm_and_rejects_existing_target(
    tmp_path: Path,
):
    source = tmp_path / "source.db"
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    _populate_store(source)
    backup_database(source, backup)

    # Reject non-empty existing target without deleting its WAL/SHM.
    existing = tmp_path / "existing.db"
    _populate_store(existing)
    existing_wal = Path(f"{existing}-wal")
    existing_wal.write_bytes(b"keep-me")
    with pytest.raises(RuntimeError, match="already exists"):
        restore_database(backup, existing)
    assert existing_wal.read_bytes() == b"keep-me"

    # Stale WAL/SHM from a later WAL transaction on the same DB lineage must be
    # removed so SQLite cannot replay stale WAL frames onto the restored database.
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO operations(operation_id, op_type, path, created_at) "
            "VALUES ('stale-wal-op', 'test', 'topics/stale', '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        stale_wal = Path(f"{restored}-wal")
        stale_shm = Path(f"{restored}-shm")
        stale_wal.write_bytes(Path(f"{source}-wal").read_bytes())
        if Path(f"{source}-shm").exists():
            stale_shm.write_bytes(Path(f"{source}-shm").read_bytes())

    restore_database(backup, restored)

    assert check_database(restored)["ok"] is True
    assert WikiClient(restored).read_page("topics/backup")["content"]["body"] == "compact backup marker"
    with SQLiteStore(restored).connection() as conn:
        leaked = conn.execute(
            "SELECT count(*) FROM operations WHERE operation_id = 'stale-wal-op'"
        ).fetchone()[0]
    assert leaked == 0


def test_sqlite_curate_reports_graph_analytics_and_prioritizes_hubs_in_undigested(
    tmp_path: Path,
):
    database_path = tmp_path / "graph_curate.db"
    store = SQLiteStore(database_path)
    store.migrate()
    long_body = "Detail sentence for digest testing. " * 40
    store.write_page("topics/isolated", "Isolated Note", {"summary": " ", "body": long_body})
    store.write_page("topics/hub", "Lakebase Sync Guide", {"summary": " ", "body": long_body})
    store.write_page("topics/hub-dup", "Lakebase Sync Guides", {"summary": "card", "body": "short"})
    store.write_page("topics/spoke-a", "Spoke Alpha", {"summary": "card", "body": "short"})
    store.write_page("topics/spoke-b", "Spoke Beta", {"summary": "card", "body": "short"})
    store.write_page("topics/bridge", "Bridge Page", {"summary": " ", "body": long_body})
    store.write_page("topics/other-1", "Other One", {"summary": "card", "body": "short"})
    store.write_page("topics/other-2", "Other Two", {"summary": "card", "body": "short"})
    store.commit_edges(
        [
            {"source_path": "topics/hub", "target_path": "topics/spoke-a", "link_type": "related"},
            {"source_path": "topics/hub", "target_path": "topics/spoke-b", "link_type": "related"},
            {"source_path": "topics/hub", "target_path": "topics/bridge", "link_type": "extends"},
            {"source_path": "topics/bridge", "target_path": "topics/other-1", "link_type": "extends"},
            {"source_path": "topics/other-1", "target_path": "topics/other-2", "link_type": "related"},
        ]
    )

    result = curate_database(database_path)

    assert result["community_count"] >= 1
    assert any(hub["path"] == "topics/hub" for hub in result["hub_pages"])
    assert any(bridge["path"] == "topics/bridge" for bridge in result["bridge_pages"])
    assert any(
        tuple(dup["paths"]) == ("topics/hub", "topics/hub-dup")
        for dup in result["near_duplicate_pages"]
    )
    undigested_paths = [item["path"] for item in result["undigested_pages"]]
    assert undigested_paths[-1] == "topics/isolated"
    assert set(undigested_paths[:2]) == {"topics/hub", "topics/bridge"}


def test_sqlite_curate_reports_stale_pages(tmp_path: Path):
    database_path = tmp_path / "stale_curate.db"
    store = SQLiteStore(database_path)
    store.migrate()
    store.write_page(
        "topics/stale",
        "Stale Fact",
        {"summary": "s", "body": "b"},
        confidence=1.0,
        half_life_days=30,
        verified_at="2026-01-01T00:00:00Z",
    )
    store.write_page(
        "topics/fresh",
        "Fresh Fact",
        {"summary": "s", "body": "b"},
        confidence=1.0,
        half_life_days=30,
        verified_at="2026-02-25T00:00:00Z",
    )
    store.write_page(
        "topics/evergreen",
        "Evergreen Fact",
        {"summary": "s", "body": "b"},
        confidence=1.0,
        half_life_days=10,
        verified_at="2025-01-01T00:00:00Z",
        tags=["evergreen"],
    )
    store.write_page(
        "topics/low-conf",
        "Low Confidence",
        {"summary": "s", "body": "b"},
        confidence=0.4,
        verified_at="2026-03-01T00:00:00Z",
    )

    as_of = "2026-03-02T00:00:00Z"
    result = curate_database(database_path, as_of=as_of)

    assert result["stale_pages"] == [
        {
            "path": "topics/stale",
            "title": "Stale Fact",
            "effective_confidence": 0.25,
            "verified_at": "2026-01-01T00:00:00Z",
            "age_days": 60.0,
        },
        {
            "path": "topics/low-conf",
            "title": "Low Confidence",
            "effective_confidence": 0.4,
            "verified_at": "2026-03-01T00:00:00Z",
            "age_days": 1.0,
        },
    ]

    strict = curate_database(database_path, min_confidence=0.95, as_of=as_of)
    assert [item["path"] for item in strict["stale_pages"]] == [
        "topics/stale",
        "topics/low-conf",
        "topics/fresh",
    ]

    with pytest.raises(ValueError):
        curate_database(database_path, min_confidence=1.5)
    with pytest.raises(ValueError):
        curate_database(database_path, as_of="not-a-timestamp")


def test_postgres_curate_reports_stale_pages(postgres_url: str):
    store = PostgresStore(postgres_url)
    store.migrate()
    store.clear_all()
    store.write_page(
        "topics/pg-stale",
        "PG Stale",
        {"summary": "s", "body": "b"},
        confidence=1.0,
        half_life_days=30,
        verified_at="2026-01-01T00:00:00Z",
    )
    store.write_page(
        "topics/pg-fresh",
        "PG Fresh",
        {"summary": "s", "body": "b"},
        confidence=1.0,
        half_life_days=30,
        verified_at="2026-02-28T00:00:00Z",
    )

    result = curate_database(postgres_url, as_of="2026-03-02T00:00:00Z")
    assert result["stale_pages"] == [
        {
            "path": "topics/pg-stale",
            "title": "PG Stale",
            "effective_confidence": 0.25,
            "verified_at": "2026-01-01T00:00:00Z",
            "age_days": 60.0,
        }
    ]

