"""Local SQLite initialization, validation, backup, and maintenance."""

from __future__ import annotations

import gzip
import json
import math
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from wikibricks.client import WikiClient
from wikibricks.curation.backlog import load_curation_backlog
from wikibricks.curation.digest import undigested_pages
from wikibricks.curation.graph_analysis import analyze_wiki_graph
from wikibricks.curation.mentions import new_mention_edges
from wikibricks.storage.content import (
    compute_page_trust,
    insert_search_chunks,
    parse_iso_timestamp,
)
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks.storage.targets import is_postgres_target

_FINGERPRINT_TABLES = (
    "pages",
    "page_versions",
    "page_aliases",
    "links",
    "sources",
    "operations",
    "sessions",
    "session_events",
    "session_event_versions",
    "sync_outbox",
    "sync_state",
    "sync_replicas",
    "curation_runs",
    "curation_patches",
    "curation_receipts",
    "curation_conflicts",
    "remote_maintenance_runs",
    "archive_pages",
    "archive_batches",
    "archive_events",
    "archive_batch_events",
    "curated_pages",
    "session_topics",
    "projects",
    "session_projects",
)


def _database_params(database_url: str) -> tuple[dict[str, str], str]:
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(database_url)
    database = params.get("dbname") or "wikibricks"
    return params, database


def _postgres_store(database_url: str):
    from wikibricks.postgres_store import PostgresStore

    return PostgresStore(database_url)


def initialize_database(database_url: str | Path, *, migrate: bool = True) -> bool:
    """Create the target database when absent, then apply migrations."""
    if not is_postgres_target(database_url):
        path = Path(database_url)
        created = not path.exists()
        if migrate:
            SQLiteStore(path).migrate()
        return created
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    params, database = _database_params(database_url)
    admin_params = dict(params)
    admin_params["dbname"] = "postgres"
    with psycopg.connect(make_conninfo(**admin_params), autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
        ).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    if migrate:
        _postgres_store(database_url).migrate()
    return not bool(exists)


CAPTURE_STALE_HOURS = 48


def capture_status(conn: Any) -> dict[str, Any]:
    """Report how long ago the newest session was recorded."""
    newest = conn.execute("SELECT max(updated_at) FROM sessions").fetchone()[0]
    if newest is None:
        return {"capture": {"last_session_at": None, "age_hours": None}, "capture_stale": True}
    if not isinstance(newest, datetime):
        newest = datetime.fromisoformat(str(newest).replace("Z", "+00:00"))
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    age_hours = max(0.0, (datetime.now(timezone.utc) - newest).total_seconds() / 3600)
    return {
        "capture": {"last_session_at": newest.isoformat(), "age_hours": round(age_hours, 1)},
        "capture_stale": age_hours > CAPTURE_STALE_HOURS,
    }


def check_database(database_url: str | Path) -> dict[str, Any]:
    if not is_postgres_target(database_url):
        store = SQLiteStore(database_url)
        store.migrate()
        with store.connection() as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            broken_pages = int(
                conn.execute(
                    "SELECT count(*) FROM pages p LEFT JOIN page_versions v "
                    "ON v.version_id = p.current_version_id "
                    "WHERE p.current_version_id IS NULL OR v.version_id IS NULL"
                ).fetchone()[0]
            )
            broken_sessions = int(
                conn.execute(
                    "SELECT count(*) FROM session_events e LEFT JOIN session_event_versions v "
                    "ON v.version_id = e.current_version_id "
                    "WHERE e.active = 1 AND (e.current_version_id IS NULL OR v.version_id IS NULL)"
                ).fetchone()[0]
            )
            capture = capture_status(conn)
        return {
            "ok": integrity == "ok" and broken_pages == 0 and broken_sessions == 0,
            "integrity": integrity,
            "broken_page_pointers": broken_pages,
            "broken_session_pointers": broken_sessions,
            "pending_outbox": store.outbox_count(),
            **capture,
        }
    store = _postgres_store(database_url)
    store.migrate()
    with store.connection() as conn:
        pg_trgm = bool(
            conn.execute(
                "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'"
            ).fetchone()
        )
        broken_pages = int(
            conn.execute(
                "SELECT count(*) FROM pages p LEFT JOIN page_versions v "
                "ON v.version_id = p.current_version_id "
                "WHERE p.current_version_id IS NULL OR v.version_id IS NULL"
            ).fetchone()[0]
        )
        broken_sessions = int(
            conn.execute(
                "SELECT count(*) FROM session_events e LEFT JOIN session_event_versions v "
                "ON v.version_id = e.current_version_id "
                "WHERE e.active AND (e.current_version_id IS NULL OR v.version_id IS NULL)"
            ).fetchone()[0]
        )
        pending_outbox = int(
            conn.execute(
                "SELECT count(*) FROM sync_outbox WHERE acknowledged_at IS NULL"
            ).fetchone()[0]
        )
        capture = capture_status(conn)
    return {
        "ok": pg_trgm and broken_pages == 0 and broken_sessions == 0,
        "pg_trgm": pg_trgm,
        "broken_page_pointers": broken_pages,
        "broken_session_pointers": broken_sessions,
        "pending_outbox": pending_outbox,
        **capture,
    }


def _analyze_connection_graph(conn: Any) -> dict[str, Any]:
    page_rows = conn.execute(
        "SELECT p.path, v.title, v.page_type FROM pages p "
        "JOIN page_versions v ON v.version_id = p.current_version_id "
        "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
        "AND v.page_type NOT IN ('session', 'archive') ORDER BY p.path"
    ).fetchall()
    edge_rows = conn.execute(
        "SELECT src.path, tgt.path, l.link_type, l.origin FROM links l "
        "JOIN pages src ON src.page_id = l.source_page_id "
        "JOIN pages tgt ON tgt.page_id = l.target_page_id "
        "WHERE src.status = 'active' AND tgt.status = 'active' "
        "AND src.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
        "AND tgt.path NOT LIKE '\\_meta/%' ESCAPE '\\'"
    ).fetchall()
    pages = [
        {"path": row[0], "title": row[1], "page_type": row[2]}
        for row in page_rows
    ]
    edges = [
        {
            "source_path": row[0],
            "target_path": row[1],
            "link_type": row[2],
            "origin": row[3],
        }
        for row in edge_rows
    ]
    return analyze_wiki_graph(pages, edges)


def _prioritize_undigested(
    undigested: list[dict[str, Any]],
    node_metrics: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    if not undigested or not node_metrics:
        return undigested
    max_degree = max((int(m.get("degree", 0)) for m in node_metrics.values()), default=0) or 1

    def _priority(item: dict[str, Any]) -> tuple[float, float, int]:
        metrics = node_metrics.get(item["path"], {})
        degree = int(metrics.get("degree", 0))
        betweenness = float(metrics.get("betweenness", 0.0))
        combined = degree + betweenness * max_degree
        return (-combined, -betweenness, -degree)

    return sorted(undigested, key=_priority)


def _stale_pages(
    conn: Any,
    *,
    min_confidence: float,
    as_of: datetime,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT p.path, v.title, v.content, v.tags, p.updated_at, p.created_at "
        "FROM pages p "
        "JOIN page_versions v ON v.version_id = p.current_version_id "
        "WHERE p.status = 'active' "
        "AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
        "AND v.page_type NOT IN ('session', 'archive') "
        "ORDER BY p.path"
    ).fetchall()
    stale: list[dict[str, Any]] = []
    for row in rows:
        content = json.loads(row[2]) if isinstance(row[2], str) else row[2]
        tags = json.loads(row[3]) if isinstance(row[3], str) else list(row[3] or [])
        fallback_ts = row[4] or row[5]
        trust = compute_page_trust(
            content,
            fallback_ts,
            tags=tags,
            as_of=as_of,
            stale_threshold=min_confidence,
        )
        if trust["stale"]:
            stale.append(
                {
                    "path": row[0],
                    "title": row[1],
                    "effective_confidence": trust["effective_confidence"],
                    "verified_at": trust["verified_at"],
                    "age_days": trust["age_days"],
                }
            )
    stale.sort(key=lambda item: (item["effective_confidence"], item["path"]))
    return stale


def curate_database(
    database_url: str | Path,
    *,
    prune_archived_sessions_after_days: int | None = None,
    min_confidence: float = 0.5,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Repair local indexes, report wiki hygiene, and apply explicit retention."""
    if (
        prune_archived_sessions_after_days is not None
        and prune_archived_sessions_after_days < 1
    ):
        raise ValueError("session retention must be at least one day")
    if (
        isinstance(min_confidence, bool)
        or not isinstance(min_confidence, (int, float))
        or not math.isfinite(float(min_confidence))
        or not (0.0 <= float(min_confidence) <= 1.0)
    ):
        raise ValueError("min_confidence must be between 0.0 and 1.0")
    as_of_dt = (
        parse_iso_timestamp(as_of)
        if as_of is not None
        else datetime.now(timezone.utc)
    )

    if not is_postgres_target(database_url):
        store = SQLiteStore(database_url)
        store.migrate()
        repaired_pages, repaired_sessions = store.repair_search_indexes()
        index_result = WikiClient(database_url, migrate=False).materialize_index()
        with store.connection() as conn:
            duplicate_rows = conn.execute(
                "SELECT group_concat(p.path, char(31)), count(*) FROM pages p "
                "JOIN page_versions v ON v.version_id = p.current_version_id "
                "WHERE p.status = 'active' AND p.path <> '_meta/index' "
                "GROUP BY v.content_hash HAVING count(*) > 1 ORDER BY min(p.path)"
            ).fetchall()
            linked_pages = store.commit_edges(new_mention_edges(conn))

        with store.connection() as conn:
            orphan_rows = conn.execute(
                "SELECT p.path FROM pages p WHERE p.status = 'active' "
                "AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' AND NOT EXISTS ("
                "SELECT 1 FROM links l WHERE l.source_page_id = p.page_id "
                "OR l.target_page_id = p.page_id) ORDER BY p.path"
            ).fetchall()
            curation_backlog = load_curation_backlog(conn)
            graph = _analyze_connection_graph(conn)
            undigested = _prioritize_undigested(
                undigested_pages(conn), graph["node_metrics"]
            )
            stale_pages = _stale_pages(
                conn,
                min_confidence=float(min_confidence),
                as_of=as_of_dt,
            )

        pruned_sessions = 0
        if prune_archived_sessions_after_days is not None:
            cutoff = (
                datetime.now(timezone.utc)
                - timedelta(days=prune_archived_sessions_after_days)
            ).isoformat()
            with store.connection(write=True) as conn:
                candidates = conn.execute(
                    "SELECT s.session_id FROM sessions s "
                    "WHERE s.updated_at < ? "
                    "AND EXISTS (SELECT 1 FROM session_events e "
                    "WHERE e.session_id = s.session_id) "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM session_event_versions v "
                    "JOIN session_events e ON e.event_id = v.event_id "
                    "WHERE e.session_id = s.session_id AND NOT EXISTS ("
                    "SELECT 1 FROM sync_outbox o "
                    "WHERE o.entity_kind = 'session_event_version' "
                    "AND o.version_id = v.version_id "
                    "AND o.acknowledged_at IS NOT NULL)) "
                    "ORDER BY s.session_id",
                    (cutoff,),
                ).fetchall()
                session_ids = [row[0] for row in candidates]
                for offset in range(0, len(session_ids), 500):
                    chunk = session_ids[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(
                        "DELETE FROM session_search_fts WHERE version_id IN ("
                        "SELECT v.version_id FROM session_event_versions v "
                        "JOIN session_events e ON e.event_id = v.event_id "
                        f"WHERE e.session_id IN ({placeholders}))",
                        chunk,
                    )
                    conn.execute(
                        "DELETE FROM sync_outbox "
                        "WHERE entity_kind = 'session_event_version' "
                        "AND acknowledged_at IS NOT NULL AND version_id IN ("
                        "SELECT v.version_id FROM session_event_versions v "
                        "JOIN session_events e ON e.event_id = v.event_id "
                        f"WHERE e.session_id IN ({placeholders}))",
                        chunk,
                    )
                    deleted = conn.execute(
                        f"DELETE FROM sessions WHERE session_id IN ({placeholders})",
                        chunk,
                    )
                    pruned_sessions += deleted.rowcount

        result = {
            "ok": True,
            "index": index_result,
            "repaired_page_search_versions": repaired_pages,
            "repaired_session_search_versions": repaired_sessions,
            "duplicate_page_groups": [
                {"paths": paths.split(chr(31)), "count": int(count)}
                for paths, count in duplicate_rows
            ],
            "orphan_pages": [row[0] for row in orphan_rows],
            "near_duplicate_pages": graph["near_duplicate_pages"],
            "hub_pages": graph["hub_pages"],
            "bridge_pages": graph["bridge_pages"],
            "community_count": graph["community_count"],
            "curation_backlog": curation_backlog,
            "undigested_pages": undigested,
            "stale_pages": stale_pages,
            "pruned_sessions": pruned_sessions,
            "linked_pages": linked_pages,
            "pending_outbox": store.outbox_count(),
        }
        store.log("curate_local", details=result)
        return result

    store = _postgres_store(database_url)
    store.migrate()
    repaired_pages = repaired_sessions = 0
    with store.connection() as conn, conn.transaction():
        page_rows = conn.execute(
            "SELECT v.version_id, v.content_text FROM pages p "
            "JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND NOT EXISTS (SELECT 1 FROM page_search_chunks c "
            "WHERE c.version_id = v.version_id)"
        ).fetchall()
        for version_id, content_text in page_rows:
            insert_search_chunks(
                conn, "page_search_chunks", version_id, content_text
            )
            repaired_pages += 1

        session_rows = conn.execute(
            "SELECT v.version_id, v.content FROM sessions s "
            "JOIN session_events e ON e.session_id = s.session_id AND e.active "
            "JOIN session_event_versions v ON v.version_id = e.current_version_id "
            "WHERE NOT EXISTS (SELECT 1 FROM session_search_chunks c "
            "WHERE c.version_id = v.version_id)"
        ).fetchall()
        for version_id, content in session_rows:
            insert_search_chunks(
                conn, "session_search_chunks", version_id, content
            )
            repaired_sessions += 1

    index_result = WikiClient(database_url, migrate=False).materialize_index()

    with store.connection() as conn:
        duplicate_rows = conn.execute(
            "SELECT array_agg(p.path ORDER BY p.path), count(*) "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path <> '_meta/index' GROUP BY v.content_hash "
            "HAVING count(*) > 1 ORDER BY min(p.path)"
        ).fetchall()
        linked_pages = store.commit_edges(new_mention_edges(conn))

    with store.connection() as conn:
        orphan_rows = conn.execute(
            "SELECT p.path FROM pages p WHERE p.status = 'active' "
            "AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND NOT EXISTS (SELECT 1 FROM links l WHERE l.source_page_id = p.page_id "
            "OR l.target_page_id = p.page_id) ORDER BY p.path"
        ).fetchall()
        curation_backlog = load_curation_backlog(conn)
        graph = _analyze_connection_graph(conn)
        undigested = _prioritize_undigested(
            undigested_pages(conn), graph["node_metrics"]
        )
        stale_pages = _stale_pages(
            conn,
            min_confidence=float(min_confidence),
            as_of=as_of_dt,
        )

    pruned_sessions = 0
    if prune_archived_sessions_after_days is not None:
        with store.connection() as conn, conn.transaction():
            candidates = conn.execute(
                "SELECT s.session_id FROM sessions s "
                "WHERE s.updated_at < now() - (%s * interval '1 day') "
                "AND EXISTS (SELECT 1 FROM session_events e "
                "WHERE e.session_id = s.session_id) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM session_event_versions v "
                "JOIN session_events e ON e.event_id = v.event_id "
                "WHERE e.session_id = s.session_id AND NOT EXISTS ("
                "SELECT 1 FROM sync_outbox o "
                "WHERE o.entity_kind = 'session_event_version' "
                "AND o.version_id = v.version_id "
                "AND o.acknowledged_at IS NOT NULL)) "
                "ORDER BY s.session_id FOR UPDATE",
                (prune_archived_sessions_after_days,),
            ).fetchall()
            session_ids = [row[0] for row in candidates]
            if session_ids:
                conn.execute(
                    "DELETE FROM sync_outbox o USING session_event_versions v, "
                    "session_events e WHERE o.version_id = v.version_id "
                    "AND v.event_id = e.event_id AND e.session_id = ANY(%s) "
                    "AND o.acknowledged_at IS NOT NULL",
                    (session_ids,),
                )
                deleted = conn.execute(
                    "DELETE FROM sessions WHERE session_id = ANY(%s)",
                    (session_ids,),
                )
                pruned_sessions = deleted.rowcount

    result = {
        "ok": True,
        "index": index_result,
        "repaired_page_search_versions": repaired_pages,
        "repaired_session_search_versions": repaired_sessions,
        "duplicate_page_groups": [
            {"paths": list(paths), "count": int(count)}
            for paths, count in duplicate_rows
        ],
        "orphan_pages": [row[0] for row in orphan_rows],
        "near_duplicate_pages": graph["near_duplicate_pages"],
        "hub_pages": graph["hub_pages"],
        "bridge_pages": graph["bridge_pages"],
        "community_count": graph["community_count"],
        "curation_backlog": curation_backlog,
        "undigested_pages": undigested,
        "stale_pages": stale_pages,
        "pruned_sessions": pruned_sessions,
        "linked_pages": linked_pages,
        "pending_outbox": store.outbox_count(),
    }
    store.log("curate_local", details=result)
    return result


def backup_database(database_url: str | Path, output: Path) -> Path:
    if not is_postgres_target(database_url):
        source = SQLiteStore(database_url)
        source.migrate()
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=f".{output.name}.", suffix=".sqlite", dir=output.parent, delete=False
        ) as handle:
            temporary_sqlite = Path(handle.name)
        temporary_output: Path | None = None
        try:
            with source.connection() as source_conn:
                with closing(sqlite3.connect(temporary_sqlite)) as destination:
                    source_conn.backup(destination)
            with closing(sqlite3.connect(temporary_sqlite)) as conn:
                with conn:
                    for table in (
                        "page_search_chunks",
                        "page_search_fts",
                        "session_search_chunks",
                        "session_search_fts",
                    ):
                        conn.execute(f'DELETE FROM "{table}"')
                conn.execute("VACUUM")
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise RuntimeError(f"backup database is invalid: {integrity}")
            if output.suffix == ".gz":
                with tempfile.NamedTemporaryFile(
                    prefix=f".{output.name}.", suffix=".gz", dir=output.parent, delete=False
                ) as handle:
                    temporary_output = Path(handle.name)
                with (
                    gzip.open(temporary_output, "wb") as compressed,
                    temporary_sqlite.open("rb") as plain,
                ):
                    shutil.copyfileobj(plain, compressed)
            else:
                temporary_output = temporary_sqlite
            os.replace(temporary_output, output)
        finally:
            temporary_sqlite.unlink(missing_ok=True)
            if temporary_output is not None:
                temporary_output.unlink(missing_ok=True)
        return output
    executable = shutil.which("pg_dump")
    if executable is None:
        raise RuntimeError("pg_dump is required for WikiBricks backups")
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            executable,
            "--dbname",
            database_url,
            "--format=custom",
            "--no-owner",
            "--no-privileges",
            "--file",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return output


def restore_database(backup: Path, database_url: str | Path) -> None:
    if not is_postgres_target(database_url):
        target = Path(database_url)
        if target.exists() and (target.is_dir() or target.stat().st_size > 0):
            raise RuntimeError("restore target database already exists")
        with backup.open("rb") as handle:
            magic = handle.read(2)
        decompressed: Path | None = None
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if magic == b"\x1f\x8b":
            with tempfile.NamedTemporaryFile(
                prefix=f".{target.name}.",
                suffix=".decompressed",
                dir=target.parent,
                delete=False,
            ) as handle:
                decompressed = Path(handle.name)
            with (
                gzip.open(backup, "rb") as compressed,
                decompressed.open("wb") as plain,
            ):
                shutil.copyfileobj(compressed, plain)
        try:
            with closing(sqlite3.connect(decompressed or backup)) as source:
                integrity = source.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise RuntimeError(f"backup database is invalid: {integrity}")
                with tempfile.NamedTemporaryFile(
                    prefix=f".{target.name}.",
                    suffix=".restore",
                    dir=target.parent,
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                try:
                    with closing(sqlite3.connect(temporary)) as destination:
                        source.backup(destination)
                    for sidecar in (Path(f"{target}-wal"), Path(f"{target}-shm")):
                        sidecar.unlink(missing_ok=True)
                    temporary.replace(target)
                    for sidecar in (Path(f"{target}-wal"), Path(f"{target}-shm")):
                        sidecar.unlink(missing_ok=True)
                finally:
                    temporary.unlink(missing_ok=True)
        finally:
            if decompressed is not None:
                decompressed.unlink(missing_ok=True)
        SQLiteStore(target).repair_search_indexes()
        return
    executable = shutil.which("pg_restore")
    if executable is None:
        raise RuntimeError("pg_restore is required for WikiBricks restores")
    created = initialize_database(database_url, migrate=False)
    if not created:
        raise RuntimeError("restore target database already exists")
    subprocess.run(
        [
            executable,
            "--dbname",
            database_url,
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            str(backup),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def database_fingerprint(database_url: str | Path) -> dict[str, dict[str, Any]]:
    if not is_postgres_target(database_url):
        store = SQLiteStore(database_url)
        store.migrate()
        result: dict[str, dict[str, Any]] = {}
        with store.connection() as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                    "AND name NOT LIKE '%\\_fts%' ESCAPE '\\' ORDER BY name"
                )
            ]
            for table in tables:
                count = int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
                result[table] = {"count": count}
        return result
    store = _postgres_store(database_url)
    from psycopg import sql

    result: dict[str, dict[str, Any]] = {}
    with store.connection() as conn:
        for table in _FINGERPRINT_TABLES:
            count, digest = conn.execute(
                sql.SQL(
                    "SELECT count(*), md5(COALESCE(string_agg(to_jsonb(t)::text, '' "
                    "ORDER BY to_jsonb(t)::text), '')) FROM {} t"
                ).format(sql.Identifier(table))
            ).fetchone()
            result[table] = {"count": int(count), "sha": digest}
    return result


def vacuum_database(database_url: str | Path) -> None:
    if not is_postgres_target(database_url):
        store = SQLiteStore(database_url)
        store.migrate()
        with store.connection() as conn:
            conn.execute("VACUUM")
        return
    import psycopg

    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("VACUUM (ANALYZE)")
