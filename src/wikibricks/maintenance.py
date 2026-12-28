"""Local SQLite initialization, validation, backup, and maintenance."""

from __future__ import annotations

import gzip
import json
import math
import os
import shutil
import sqlite3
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
    parse_iso_timestamp,
)
from wikibricks.storage.sqlite_store import (
    SQLiteStore,
    clear_search_index,
    delete_session_chunks,
)


def initialize_database(database_url: str | Path) -> bool:
    """Create the local database when absent, then apply migrations."""
    store = SQLiteStore(database_url)
    created = not store.database_path.exists()
    store.migrate()
    return created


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
            for session_id in session_ids:
                delete_session_chunks(conn, session_id)
            for offset in range(0, len(session_ids), 500):
                chunk = session_ids[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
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


def backup_database(database_url: str | Path, output: Path) -> Path:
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
                clear_search_index(conn, "page")
                clear_search_index(conn, "session")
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
                # Level 1 is about three times faster than the default for a 9% larger file.
                gzip.open(temporary_output, "wb", compresslevel=1) as compressed,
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


def restore_database(backup: Path, database_url: str | Path) -> None:
    restored = SQLiteStore(database_url)
    target = restored.database_path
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
    restored.migrate()
    restored.repair_search_indexes()


def vacuum_database(database_url: str | Path) -> None:
    store = SQLiteStore(database_url)
    store.migrate()
    with store.connection() as conn:
        conn.execute("VACUUM")
