"""Regression tests for forward-only SQLite migrations."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import wikibricks
from wikibricks.maintenance import backup_database, restore_database
from wikibricks.storage.sqlite_store import SQLiteStore


def _apply_migrations(db_path: Path, *names: str) -> None:
    """Create a database at an older schema version."""
    directory = Path(wikibricks.__file__).parent / "sql" / "sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for name in names:
            conn.executescript((directory / name).read_text())
            conn.execute("INSERT INTO schema_migrations VALUES (?, '2026-12-01T00:00:00+00:00')", (name,))
        conn.commit()
    finally:
        conn.close()


def _legacy_tables() -> list[str]:
    """Tables missing from a DB applied between 5893121 and b7ea656."""
    return ["links", "sources", "operations", "background_leases", "sync_state"]


def _build_post5893121_db(db_path: Path) -> None:
    """
    Simulate the live DB that applied 0001_core.sql between commits 5893121
    (15:21 +02:00) and b7ea656 (15:28 +02:00) on 2026-09-01.

    At that moment 0001 contained only the core tables from 5893121. The three
    tables added by b7ea656 (links, sources, operations) and the two added by
    633d277 (background_leases, sync_state) were not yet present.

    Strategy: apply only 0001 and 0002, then DROP the 5 late-added tables so that
    migrate() sees a legacy DB with only those two recorded.
    """
    _apply_migrations(db_path, "0001_core.sql", "0002_sync.sql")
    conn = sqlite3.connect(db_path)
    try:
        for table in _legacy_tables():
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()


def _schema_objects(db_path: Path) -> set[tuple[str, str]]:
    """Return (type, name) for all tables and indexes, excluding FTS shadow tables."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('table', 'index') "
            "AND name NOT LIKE '%_fts%' "
            "AND name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name"
        ).fetchall()
        return {(row[0], row[1]) for row in rows}
    finally:
        conn.close()


def test_migrate_recovers_all_five_late_added_tables(tmp_path: Path) -> None:
    """
    migrate() must add all 5 tables missing from the live legacy DB.
    """
    db_path = tmp_path / "legacy.db"
    _build_post5893121_db(db_path)

    store = SQLiteStore(db_path)
    store.migrate()

    # sync_state: get_sync_cursor must not raise OperationalError
    cursor = store.get_sync_cursor("lakebase")
    assert cursor == {}
    store.set_sync_cursor("lakebase", {"after": 42})
    assert store.get_sync_cursor("lakebase") == {"after": 42}

    # background_leases: acquire_lease must succeed
    assert store.acquire_lease("bg-test", "worker", 60)

    # operations: log must succeed
    store.log("test_op", path="topics/test", details={"x": 1})

    # sources: ingest_source must succeed
    source_id = store.ingest_source("https://example.com", title="Test source")
    assert source_id

    # links: commit_edges requires two pages; write them first
    store.write_page("topics/a", "Page A", {"summary": "A", "body": ""})
    store.write_page("topics/b", "Page B", {"summary": "B", "body": ""})
    written = store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related"}]
    )
    assert written == 1


def test_upgraded_schema_matches_fresh_schema(tmp_path: Path) -> None:
    """
    After migrate() runs on the post-5893121 legacy schema the set of tables
    and indexes (excluding FTS shadow tables) must be identical to a fresh DB.
    This generic check would have caught the 5-table gap.
    """
    legacy_path = tmp_path / "legacy.db"
    fresh_path = tmp_path / "fresh.db"

    _build_post5893121_db(legacy_path)
    SQLiteStore(legacy_path).migrate()

    SQLiteStore(fresh_path).migrate()

    assert _schema_objects(legacy_path) == _schema_objects(fresh_path)


def test_migrate_is_idempotent_on_fresh_db(tmp_path: Path) -> None:
    """Calling migrate() twice on a new DB must not raise or duplicate rows."""
    store = SQLiteStore(tmp_path / "fresh.db")
    store.migrate()

    with store.connection() as conn:
        count_before = conn.execute(
            "SELECT count(*) FROM schema_migrations"
        ).fetchone()[0]

    store.migrate()

    with store.connection() as conn:
        count_after = conn.execute(
            "SELECT count(*) FROM schema_migrations"
        ).fetchone()[0]

    assert count_after == count_before
    assert count_after >= 3


_V5 = (
    "0001_core.sql",
    "0002_sync.sql",
    "0003_backfill_late_tables.sql",
    "0004_session_topics.sql",
    "0005_projects.sql",
)


def _build_v5_store(db_path: Path, *, chunks: bool = True) -> SQLiteStore:
    """A 0.19.0 store with one session, indexed the way 0.19.0 indexed it."""
    _apply_migrations(db_path, *_V5)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO sessions VALUES ('s1','test','one','u',NULL,NULL,NULL,NULL,"
            "'test-sessions/u/one','One','{}','h','2026-12-01','2026-12-01')"
        )
        conn.execute("INSERT INTO session_events VALUES ('e1','s1','0',0,'v1',1)")
        conn.execute(
            "INSERT INTO session_event_versions VALUES "
            "('v1','e1',1,'user','legacy marker text','{}',NULL,'h','2026-12-01')"
        )
        if chunks:
            conn.execute(
                "INSERT INTO session_search_chunks VALUES (7,'v1',0,0,18,'legacy marker text')"
            )
            conn.execute("INSERT INTO session_search_fts VALUES ('v1','legacy marker text')")
        conn.commit()
    finally:
        conn.close()
    return SQLiteStore(db_path)


def test_compact_search_migration_keeps_results_and_drops_the_text_copies(tmp_path: Path) -> None:
    store = _build_v5_store(tmp_path / "v5.db")

    store.migrate()

    assert [hit["path"] for hit in store.search("legacy marker")] == ["test-sessions/u/one"]
    assert store.repair_search_indexes() == (0, 0)
    assert store.read_session_events("test", "one")[0].content == "legacy marker text"
    with store.connection() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not {name for name in tables if "_search_" in name}
        assert conn.execute("SELECT chunk_text FROM session_fts").fetchone()[0] is None
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_restore_accepts_a_backup_from_the_previous_schema(tmp_path: Path) -> None:
    backup = tmp_path / "v5-backup.db"
    _build_v5_store(backup, chunks=False)

    restore_database(backup, tmp_path / "restored.db")

    hits = SQLiteStore(tmp_path / "restored.db").search("legacy marker")
    assert [hit["path"] for hit in hits] == ["test-sessions/u/one"]
    backup_database(tmp_path / "restored.db", tmp_path / "again.db.gz")


def test_migrate_does_not_wait_for_a_writer_when_the_schema_is_current(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "busy.db")
    store.migrate()

    with store.connection(write=True):
        started = time.monotonic()
        SQLiteStore(tmp_path / "busy.db").migrate()

    assert time.monotonic() - started < 2
