"""Local SQLite storage for WikiBricks."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from wikibricks.models import IngestResult, SessionEvent, SessionRecord
from wikibricks.session_ingest import (
    session_content_hash,
    session_identity,
    session_page_path,
    session_title,
)
from wikibricks.storage.content import (
    VersionConflictError,
    apply_page_trust,
    canonical_hash,
    compute_page_trust,
    edge_confidence,
    escape_like,
    iter_search_chunks,
    merge_edge_confidence,
    page_content_hash,
    parse_iso_timestamp,
    validate_freshness,
    validate_page_path,
    validate_trust_metadata,
)
from wikibricks.storage.search import _snippet, select_hits
from wikibricks.storage.targets import POSTGRES_NOT_LOCAL, is_postgres_target

DEFAULT_DATABASE_PATH = Path.home() / ".wikibricks" / "wikibricks.db"
_UNSET = object()
_HIGH_SIGNAL_LINK_TYPES = (
    "contradicts",
    "supersedes",
    "extends",
    "cites",
    "depends_on",
    "supports",
    "related",
)
_LINK_TYPE_PRIORITY = {
    link_type: idx for idx, link_type in enumerate(_HIGH_SIGNAL_LINK_TYPES)
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _insert_chunks(
    conn: sqlite3.Connection,
    kind: Literal["page", "session"],
    version_id: str,
    text: str,
) -> None:
    for _start, _end, chunk in iter_search_chunks(text):
        chunk_id = conn.execute(
            f"INSERT INTO {kind}_chunks(version_id) VALUES (?)", (version_id,)
        ).lastrowid
        conn.execute(
            f"INSERT INTO {kind}_fts(rowid, chunk_text) VALUES (?, ?)", (chunk_id, chunk)
        )


def delete_session_chunks(conn: sqlite3.Connection, session_id: str) -> None:
    """Remove one session from the search index while its event text still exists."""
    versions = conn.execute(
        "SELECT v.version_id, v.content FROM session_event_versions v "
        "JOIN session_events e ON e.event_id = v.event_id WHERE e.session_id = ?",
        (session_id,),
    )
    for version_id, content in versions:
        chunk_ids = conn.execute(
            "SELECT chunk_id FROM session_chunks WHERE version_id = ? ORDER BY chunk_id",
            (version_id,),
        ).fetchall()
        # A contentless index needs the indexed text again to remove an entry.
        for (chunk_id,), (_start, _end, chunk) in zip(chunk_ids, iter_search_chunks(content)):
            conn.execute(
                "INSERT INTO session_fts(session_fts, rowid, chunk_text) VALUES ('delete', ?, ?)",
                (chunk_id, chunk),
            )
        conn.execute("DELETE FROM session_chunks WHERE version_id = ?", (version_id,))


def clear_search_index(conn: sqlite3.Connection, kind: Literal["page", "session"]) -> None:
    """Empty one search index. `repair_search_indexes` rebuilds it from the stored text."""
    conn.execute(f"DELETE FROM {kind}_chunks")
    conn.execute(f"INSERT INTO {kind}_fts({kind}_fts) VALUES ('delete-all')")


class SQLiteStore:
    """Own SQLite connections and expose the local storage contract."""

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        failpoint: Callable[[str], None] | None = None,
    ) -> None:
        configured = database_path or os.environ.get("WIKIBRICKS_DATABASE_PATH")
        if is_postgres_target(configured):
            raise RuntimeError(POSTGRES_NOT_LOCAL)
        self.database_path = Path(configured or DEFAULT_DATABASE_PATH).expanduser()
        self._failpoint = failpoint or (lambda _stage: None)

    def _open(self) -> sqlite3.Connection:
        self.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            self.database_path.parent.chmod(0o700)
        conn = sqlite3.connect(self.database_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self) -> None:
        migration_dir = Path(__file__).parents[1] / "sql" / "sqlite"
        migrations = sorted(migration_dir.glob("*.sql"))
        if not migrations:
            raise RuntimeError("WikiBricks SQLite migrations are missing")
        # Every command and server start calls this, so do not queue for the write lock
        # behind a running import when there is nothing to apply.
        with self.connection() as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'"
            ).fetchone():
                applied = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
                if applied.issuperset(migration.name for migration in migrations):
                    return
        with self.connection(write=True) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                row[0] for row in conn.execute("SELECT name FROM schema_migrations")
            }
            for migration in migrations:
                if migration.name in applied:
                    continue
                for statement in migration.read_text().split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at) VALUES (?, ?)",
                    (migration.name, _now()),
                )

    def write_page(
        self,
        path: str,
        title: str,
        content_json: str | dict[str, Any],
        page_type: str = "concept",
        created_by: str = "agent",
        tags: list[str] | None = None,
        source_ids: list[str] | None = None,
        parent_id: str | None = None,
        chunk_index: int | None = None,
        content_text_override: str | None = None,
        *,
        confidence: float | None = None,
        verified_at: str | None = None,
        half_life_days: float | None = None,
        expected_version: int | None = None,
    ) -> str:
        validate_page_path(path)
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer")
        content = json.loads(content_json) if isinstance(content_json, str) else content_json
        if not isinstance(content, dict):
            raise TypeError("page content must be a JSON object")
        validate_trust_metadata(
            confidence=confidence,
            verified_at=verified_at,
            half_life_days=half_life_days,
        )
        content_text = content_text_override
        if content_text is None:
            content_text = " ".join(
                str(content.get(key) or "") for key in ("summary", "body")
            ).strip()
        with self.connection(write=True) as conn:
            existing = conn.execute(
                "SELECT status FROM pages WHERE path = ?", (path,)
            ).fetchone()
            if existing and existing["status"] != "active":
                raise ValueError(f"wiki page is superseded: {path}")
            message, _version_id = self.write_page_in_connection(
                conn,
                path,
                title,
                content,
                page_type=page_type,
                created_by=created_by,
                tags=tags or [],
                source_ids=source_ids,
                parent_id=parent_id,
                chunk_index=chunk_index,
                content_text=content_text,
                confidence=confidence,
                verified_at=verified_at,
                half_life_days=half_life_days,
                expected_version=expected_version,
            )
            self._failpoint("before_commit")
        return message

    def write_page_in_connection(
        self,
        conn: sqlite3.Connection,
        path: str,
        title: str,
        content: dict[str, Any],
        *,
        page_type: str,
        created_by: str,
        tags: list[str],
        source_ids: list[str] | None,
        parent_id: str | None,
        chunk_index: int | None,
        content_text: str,
        curation_patch_id: str | None = None,
        expected_base_content_hash: str | None | object = _UNSET,
        confidence: float | None = None,
        verified_at: str | None = None,
        half_life_days: float | None = None,
        expected_version: int | None = None,
    ) -> tuple[str, str]:
        """Write one curated page version inside an existing transaction."""
        validate_page_path(path)
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer")
        existing = conn.execute(
            "SELECT p.page_id, p.status, v.version, v.content_hash, v.content "
            "FROM pages p LEFT JOIN page_versions v "
            "ON v.version_id = p.current_version_id WHERE p.path = ?",
            (path,),
        ).fetchone()
        if expected_base_content_hash is not _UNSET:
            if expected_base_content_hash is None and existing:
                raise RuntimeError(f"curation create path already exists: {path}")
            if expected_base_content_hash is not None and (
                not existing or existing["content_hash"] != expected_base_content_hash
            ):
                raise RuntimeError(f"curation base changed: {path}")
        timestamp = _now()
        existing_content = (
            json.loads(existing["content"])
            if existing and existing["content"]
            else None
        )
        merged_content = apply_page_trust(
            content,
            existing_content=existing_content,
            confidence=confidence,
            verified_at=verified_at,
            half_life_days=half_life_days,
            write_timestamp=timestamp,
        )
        page_hash = page_content_hash(
            title=title,
            page_type=page_type,
            content=merged_content,
            content_text=content_text,
            tags=tags,
            source_ids=source_ids,
            parent_id=parent_id,
            chunk_index=chunk_index,
        )
        if existing:
            if existing["status"] != "active":
                raise RuntimeError(f"curation target is not active: {path}")
            actual_version = int(existing["version"])
            if existing["content_hash"] == page_hash:
                if expected_version is not None and expected_version not in (
                    actual_version,
                    actual_version - 1,
                ):
                    raise VersionConflictError(
                        path,
                        expected_version=expected_version,
                        actual_version=actual_version,
                    )
                current = conn.execute(
                    "SELECT current_version_id FROM pages WHERE page_id = ?",
                    (existing["page_id"],),
                ).fetchone()[0]
                return f"Wiki page unchanged: {path}", str(current)
            if expected_version is not None and expected_version != actual_version:
                raise VersionConflictError(
                    path,
                    expected_version=expected_version,
                    actual_version=actual_version,
                )
            page_id = existing["page_id"]
            version = actual_version + 1
        else:
            if expected_version is not None and expected_version != 0:
                raise VersionConflictError(
                    path,
                    expected_version=expected_version,
                    actual_version=0,
                )
            page_id = str(uuid4())
            version = 1
            conn.execute(
                "INSERT INTO pages(page_id, path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (page_id, path, timestamp, timestamp),
            )
        version_id = str(uuid4())
        conn.execute(
            "INSERT INTO page_versions("
            "version_id, page_id, version, title, page_type, content, content_text, "
            "tags, source_ids, parent_id, chunk_index, created_by, content_hash, "
            "curation_patch_id, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                version_id,
                page_id,
                version,
                title,
                page_type,
                _json(merged_content),
                content_text,
                _json(tags),
                _json(source_ids) if source_ids is not None else None,
                parent_id,
                chunk_index,
                created_by,
                page_hash,
                curation_patch_id,
                timestamp,
            ),
        )
        conn.execute(
            "UPDATE pages SET current_version_id = ?, updated_at = ? WHERE page_id = ?",
            (version_id, timestamp, page_id),
        )
        _insert_chunks(conn, "page", version_id, content_text)
        conn.execute(
            "INSERT INTO sync_outbox("
            "event_id, entity_kind, entity_id, version_id, payload_hash, created_at"
            ") VALUES (?, 'page_version', ?, ?, ?, ?)",
            (str(uuid4()), page_id, version_id, page_hash, timestamp),
        )
        return f"Wrote wiki page: {path}", version_id

    def read_page(
        self,
        path: str,
        *,
        as_of: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any] | None:
        with self.connection() as conn:
            allowed_page_ids: frozenset[str] | None = None
            allowed_session_ids: frozenset[str] | None = None
            if project is not None:
                from wikibricks.projects import project_membership

                membership = project_membership(conn, project)
                allowed_page_ids = membership.page_ids
                allowed_session_ids = membership.session_ids
            row = conn.execute(
                "SELECT p.page_id, p.path, v.title, v.page_type, v.content, "
                "v.content_text, v.tags, v.created_by, p.created_at, p.updated_at, "
                "v.version FROM pages p JOIN page_versions v "
                "ON v.version_id = p.current_version_id "
                "WHERE p.page_id = COALESCE("
                "(SELECT page_id FROM pages WHERE path = ? AND status = 'active'), "
                "(SELECT target_page_id FROM page_aliases WHERE alias_path = ?)) "
                "AND p.status = 'active'",
                (path, path),
            ).fetchone()
            if row:
                if allowed_page_ids is not None and str(row["page_id"]) not in allowed_page_ids:
                    return None
                outgoing_rows = conn.execute(
                    "SELECT target.page_id, target.path, v.title, l.link_type, l.origin, l.metadata "
                    "FROM links l "
                    "JOIN pages target ON target.page_id = l.target_page_id "
                    "JOIN page_versions v ON v.version_id = target.current_version_id "
                    "WHERE l.source_page_id = ? AND target.status = 'active' "
                    "ORDER BY target.path, l.link_type",
                    (row["page_id"],),
                ).fetchall()
                incoming_rows = conn.execute(
                    "SELECT source.page_id, source.path, v.title, l.link_type, l.origin, l.metadata "
                    "FROM links l "
                    "JOIN pages source ON source.page_id = l.source_page_id "
                    "JOIN page_versions v ON v.version_id = source.current_version_id "
                    "WHERE l.target_page_id = ? AND source.status = 'active' "
                    "ORDER BY source.path, l.link_type",
                    (row["page_id"],),
                ).fetchall()
                if allowed_page_ids is not None:
                    outgoing_rows = [
                        link for link in outgoing_rows if str(link[0]) in allowed_page_ids
                    ]
                    incoming_rows = [
                        link for link in incoming_rows if str(link[0]) in allowed_page_ids
                    ]
                content = json.loads(row["content"])
                tags = json.loads(row["tags"])
                trust = compute_page_trust(
                    content,
                    row["updated_at"] or row["created_at"],
                    tags=tags,
                    as_of=as_of,
                )
                return {
                    "page_id": row["page_id"],
                    "path": row["path"],
                    "title": row["title"],
                    "page_type": row["page_type"],
                    "content": content,
                    "content_text": row["content_text"],
                    "tags": tags,
                    "created_by": row["created_by"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "version": row["version"],
                    **trust,
                    "outgoing_links": [
                        {
                            "path": link[1],
                            "title": link[2],
                            "link_type": link[3],
                            "origin": link[4],
                            "metadata": json.loads(link[5]),
                        }
                        for link in outgoing_rows
                    ],
                    "incoming_links": [
                        {
                            "path": link[1],
                            "title": link[2],
                            "link_type": link[3],
                            "origin": link[4],
                            "metadata": json.loads(link[5]),
                        }
                        for link in incoming_rows
                    ],
                }
            session = conn.execute(
                "SELECT session_id, page_path, title, created_at, updated_at "
                "FROM sessions WHERE page_path = ?",
                (path,),
            ).fetchone()
            if not session:
                return None
            if (
                allowed_session_ids is not None
                and str(session["session_id"]) not in allowed_session_ids
            ):
                return None
            events = self._read_event_rows(conn, session["session_id"])
        body = "\n\n".join(f"[{event.kind}]\n{event.content}" for event in events)
        return {
            "page_id": session["session_id"],
            "path": session["page_path"],
            "title": session["title"],
            "page_type": "session",
            "content": {"summary": session["title"], "body": body},
            "content_text": body,
            "tags": ["session"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "version": 1,
            "events": [event.to_dict() for event in events],
        }

    def list_pages(self, path_prefix: str | None = None) -> list[dict[str, Any]]:
        like = f"{escape_like(path_prefix)}%" if path_prefix else "%"
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT p.page_id, p.path, v.title, v.page_type, v.version, v.tags "
                "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
                "WHERE p.path LIKE ? ESCAPE '\\' AND p.status = 'active' "
                "UNION ALL SELECT session_id, page_path, title, 'session', 1, '[\"session\"]' "
                "FROM sessions WHERE page_path LIKE ? ESCAPE '\\' ORDER BY 2",
                (like, like),
            ).fetchall()
        return [
            {
                "page_id": str(row[0]) if row[0] is not None else None,
                "path": row[1],
                "title": row[2],
                "page_type": row[3],
                "version": row[4],
                "tags": json.loads(row[5]) if isinstance(row[5], str) else list(row[5] or []),
            }
            for row in rows
        ]

    def history(self, path: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT v.version_id, v.version, v.title, v.page_type, v.content, "
                "v.content_text, v.tags, v.created_by, v.content_hash, v.created_at "
                "FROM page_versions v JOIN pages p ON p.page_id = v.page_id "
                "WHERE p.path = ? ORDER BY v.version DESC",
                (path,),
            ).fetchall()
        return [
            {
                "version_id": row["version_id"],
                "version": row["version"],
                "title": row["title"],
                "page_type": row["page_type"],
                "content": json.loads(row["content"]),
                "content_text": row["content_text"],
                "tags": json.loads(row["tags"]),
                "created_by": row["created_by"],
                "content_hash": row["content_hash"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def current_page_state(self, path: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT p.page_id, p.path, p.status, p.superseded_by_page_id, "
                "v.version_id, v.version, v.title, v.page_type, v.content, "
                "v.content_text, v.tags, v.source_ids, v.parent_id, v.chunk_index, "
                "v.content_hash FROM pages p JOIN page_versions v "
                "ON v.version_id = p.current_version_id WHERE p.path = ?",
                (path,),
            ).fetchone()
        if not row:
            return None
        return {
            "page_id": row["page_id"],
            "path": row["path"],
            "status": row["status"],
            "superseded_by_page_id": row["superseded_by_page_id"],
            "version_id": row["version_id"],
            "version": row["version"],
            "title": row["title"],
            "page_type": row["page_type"],
            "content": json.loads(row["content"]),
            "content_text": row["content_text"],
            "tags": json.loads(row["tags"]),
            "source_ids": (
                json.loads(row["source_ids"])
                if row["source_ids"] is not None
                else None
            ),
            "parent_id": row["parent_id"],
            "chunk_index": row["chunk_index"],
            "content_hash": row["content_hash"],
        }

    def outbox_count(self) -> int:
        with self.connection() as conn:
            return int(
                conn.execute(
                    "SELECT count(*) FROM sync_outbox WHERE acknowledged_at IS NULL"
                ).fetchone()[0]
            )

    def pending_outbox(self, limit: int = 1000) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("outbox limit must be positive")
        with self.connection() as conn:
            first = conn.execute(
                "SELECT batch_id FROM sync_outbox "
                "WHERE acknowledged_at IS NULL ORDER BY sequence LIMIT 1"
            ).fetchone()
            if not first:
                return []
            if first["batch_id"]:
                rows = conn.execute(
                    "SELECT sequence, event_id, entity_kind, entity_id, version_id, "
                    "payload_hash, batch_id, created_at FROM sync_outbox "
                    "WHERE acknowledged_at IS NULL AND batch_id = ? "
                    "ORDER BY sequence",
                    (first["batch_id"],),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT sequence, event_id, entity_kind, entity_id, version_id, "
                    "payload_hash, batch_id, created_at FROM sync_outbox "
                    "WHERE acknowledged_at IS NULL AND batch_id IS NULL "
                    "ORDER BY sequence LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def assign_outbox_batch(self, sequences: list[int], batch_id: UUID) -> None:
        if not sequences:
            return
        placeholders = ",".join("?" for _ in sequences)
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE sync_outbox SET batch_id = ? "
                f"WHERE sequence IN ({placeholders}) AND acknowledged_at IS NULL "
                "AND (batch_id IS NULL OR batch_id = ?)",
                (str(batch_id), *sequences, str(batch_id)),
            )

    def acknowledge_outbox_batch(self, batch_id: UUID) -> int:
        with self.connection(write=True) as conn:
            return conn.execute(
                "UPDATE sync_outbox SET acknowledged_at = ? "
                "WHERE batch_id = ? AND acknowledged_at IS NULL",
                (_now(), str(batch_id)),
            ).rowcount

    def get_sync_cursor(self, target: str) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT cursor FROM sync_state WHERE target = ?",
                (target,),
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def set_sync_cursor(self, target: str, cursor: dict[str, Any]) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO sync_state(target, cursor, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(target) DO UPDATE SET cursor = excluded.cursor, "
                "updated_at = excluded.updated_at",
                (target, _json(cursor), _now()),
            )

    def log(
        self,
        op_type: str,
        *,
        path: str | None = None,
        query: str | None = None,
        details: Any = None,
    ) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO operations(operation_id, op_type, path, query, details, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(uuid4()),
                    op_type,
                    path,
                    query,
                    _json(details) if details is not None else None,
                    _now(),
                ),
            )

    def ingest_source(
        self,
        uri: str,
        *,
        title: str | None = None,
        content_text: str | None = None,
        source_type: str = "manual",
    ) -> str:
        source_id = str(uuid5(NAMESPACE_URL, f"wikibricks:source:{source_type}:{uri}"))
        with self.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO sources(source_id, source_type, uri, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET "
                "metadata = excluded.metadata",
                (
                    source_id,
                    source_type,
                    uri,
                    _json({"title": title, "content_text": content_text}),
                    _now(),
                ),
            )
        return source_id

    def commit_edges(self, edges: list[dict[str, Any]]) -> int:
        written = 0
        with self.connection(write=True) as conn:
            for edge in edges:
                source_id = edge.get("source_page_id")
                target_id = edge.get("target_page_id")
                if edge.get("source_path"):
                    row = conn.execute(
                        "SELECT page_id FROM pages WHERE path = ?",
                        (edge["source_path"],),
                    ).fetchone()
                    source_id = row[0] if row else None
                if edge.get("target_path"):
                    row = conn.execute(
                        "SELECT page_id FROM pages WHERE path = ?",
                        (edge["target_path"],),
                    ).fetchone()
                    target_id = row[0] if row else None
                if not source_id or not target_id:
                    continue
                link_type = str(edge.get("link_type") or "related")
                incoming_origin = str(edge.get("origin") or "manual")
                incoming_metadata = {
                    key: edge[key]
                    for key in ("confidence", "evidence")
                    if key in edge
                }
                existing = conn.execute(
                    "SELECT link_id, origin, metadata FROM links "
                    "WHERE source_page_id = ? AND target_page_id = ? AND link_type = ?",
                    (str(source_id), str(target_id), link_type),
                ).fetchone()
                before = conn.total_changes
                if existing:
                    existing_meta = (
                        json.loads(existing["metadata"])
                        if isinstance(existing["metadata"], str)
                        else dict(existing["metadata"] or {})
                    )
                    merged_origin, merged_meta = merge_edge_confidence(
                        str(existing["origin"]),
                        existing_meta,
                        incoming_origin,
                        incoming_metadata,
                    )
                    conn.execute(
                        "UPDATE links SET origin = ?, metadata = ? WHERE link_id = ?",
                        (merged_origin, _json(merged_meta), existing["link_id"]),
                    )
                else:
                    incoming_metadata["confidence"] = edge_confidence(
                        incoming_origin, incoming_metadata
                    )
                    conn.execute(
                        "INSERT INTO links(link_id, source_page_id, target_page_id, link_type, "
                        "origin, metadata, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            str(uuid4()),
                            str(source_id),
                            str(target_id),
                            link_type,
                            incoming_origin,
                            _json(incoming_metadata),
                            _now(),
                        ),
                    )
                written += int(conn.total_changes > before)
        return written

    def graph_neighbors(
        self,
        path: str,
        *,
        depth: int = 1,
        link_types: list[str] | None = None,
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        if depth < 1 or depth > 3:
            raise ValueError("graph traversal supports depth between 1 and 3")
        filter_sql = ""
        link_type_params: list[Any] = []
        if link_types:
            filter_sql = f" AND l.link_type IN ({','.join('?' for _ in link_types)})"
            link_type_params = list(link_types)
        if depth == 1:
            with self.connection() as conn:
                allowed_page_ids: frozenset[str] | None = None
                if project is not None:
                    from wikibricks.projects import project_membership

                    allowed_page_ids = project_membership(conn, project).page_ids
                    if not allowed_page_ids:
                        return []
                scope_sql = ""
                scope_params: list[Any] = []
                if allowed_page_ids is not None:
                    allowed_json = _json(sorted(allowed_page_ids))
                    scope_sql = (
                        " AND source.page_id IN (SELECT value FROM json_each(?))"
                        " AND target.page_id IN (SELECT value FROM json_each(?))"
                    )
                    scope_params = [allowed_json, allowed_json]
                rows = conn.execute(
                    "SELECT target.path, v.title, l.link_type, l.origin, l.metadata "
                    "FROM pages source JOIN links l ON l.source_page_id = source.page_id "
                    "JOIN pages target ON target.page_id = l.target_page_id "
                    "JOIN page_versions v ON v.version_id = target.current_version_id "
                    "WHERE source.path = ? AND target.status = 'active'"
                    + filter_sql
                    + scope_sql
                    + " ORDER BY target.path",
                    [path, *link_type_params, *scope_params],
                ).fetchall()
            return [
                {
                    "path": row[0],
                    "title": row[1],
                    "link_type": row[2],
                    "origin": row[3],
                    "metadata": json.loads(row[4]),
                }
                for row in rows
            ]

        with self.connection() as conn:
            allowed_page_ids = None
            allowed_json = None
            if project is not None:
                from wikibricks.projects import project_membership

                allowed_page_ids = project_membership(conn, project).page_ids
                if not allowed_page_ids:
                    return []
                allowed_json = _json(sorted(allowed_page_ids))
            start = conn.execute(
                "SELECT page_id, path FROM pages WHERE path = ?",
                (path,),
            ).fetchone()
            if not start:
                return []
            if allowed_page_ids is not None and str(start["page_id"]) not in allowed_page_ids:
                return []
            active_page_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT page_id FROM pages WHERE status = 'active'"
                ).fetchall()
                if allowed_page_ids is None or str(row[0]) in allowed_page_ids
            ]
            out_degrees = {
                row[0]: int(row[1])
                for row in conn.execute(
                    "SELECT l.source_page_id, count(*) "
                    "FROM links l "
                    "JOIN pages s ON s.page_id = l.source_page_id "
                    "JOIN pages t ON t.page_id = l.target_page_id "
                    "WHERE s.status = 'active' AND t.status = 'active' "
                    "GROUP BY l.source_page_id"
                ).fetchall()
            }
            all_degrees = sorted(out_degrees.get(pid, 0) for pid in active_page_ids)
            p95_degree = (
                all_degrees[int(0.95 * (len(all_degrees) - 1))]
                if all_degrees
                else 0
            )
            hub_cap = max(20, p95_degree)

            visited: set[str] = {str(start["page_id"])}
            frontier: list[tuple[str, str]] = [(str(start["page_id"]), str(start["path"]))]
            discovered: list[dict[str, Any]] = []
            scope_target_sql = (
                " AND target.page_id IN (SELECT value FROM json_each(?))"
                if allowed_json is not None
                else ""
            )

            for hop in range(1, depth + 1):
                if not frontier:
                    break
                next_frontier: list[tuple[str, str]] = []
                for current_id, current_path in sorted(frontier, key=lambda item: item[1]):
                    query_params: list[Any] = [current_id, *link_type_params]
                    if allowed_json is not None:
                        query_params.append(allowed_json)
                    rows = conn.execute(
                        "SELECT target.page_id, target.path, v.title, l.link_type, l.origin, l.metadata "
                        "FROM links l "
                        "JOIN pages target ON target.page_id = l.target_page_id "
                        "JOIN page_versions v ON v.version_id = target.current_version_id "
                        "WHERE l.source_page_id = ? AND target.status = 'active'"
                        + filter_sql
                        + scope_target_sql
                        + " ORDER BY target.path, l.link_type",
                        query_params,
                    ).fetchall()
                    for row in rows:
                        target_id = str(row[0])
                        if target_id in visited:
                            continue
                        visited.add(target_id)
                        target_path = str(row[1])
                        discovered.append(
                            {
                                "path": target_path,
                                "title": row[2],
                                "link_type": row[3],
                                "origin": row[4],
                                "metadata": json.loads(row[5]),
                                "hop": hop,
                                "via_path": current_path,
                            }
                        )
                        if hop < depth and out_degrees.get(target_id, 0) <= hub_cap:
                            next_frontier.append((target_id, target_path))
                frontier = next_frontier

        discovered.sort(key=lambda item: (item["hop"], item["path"]))
        return discovered

    def acquire_lease(
        self,
        name: str,
        owner: str,
        ttl_seconds: int,
        *,
        now: float | None = None,
    ) -> bool:
        if ttl_seconds < 1:
            raise ValueError("lease ttl must be positive")
        current = datetime.now(timezone.utc).timestamp() if now is None else now
        expires = current + ttl_seconds
        with self.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO background_leases(name, owner, expires_at, renewed_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
                "owner = excluded.owner, expires_at = excluded.expires_at, "
                "renewed_at = excluded.renewed_at WHERE background_leases.owner = excluded.owner "
                "OR background_leases.expires_at <= excluded.renewed_at",
                (name, owner, expires, current),
            )
            lease = conn.execute(
                "SELECT owner, expires_at FROM background_leases WHERE name = ?",
                (name,),
            ).fetchone()
        return bool(lease and lease["owner"] == owner and lease["expires_at"] == expires)

    def release_lease(self, name: str, owner: str) -> bool:
        with self.connection(write=True) as conn:
            deleted = conn.execute(
                "DELETE FROM background_leases WHERE name = ? AND owner = ?",
                (name, owner),
            ).rowcount
        return deleted > 0

    @staticmethod
    def _search_repairs(conn: sqlite3.Connection) -> tuple[list[str], list[str], list[str]]:
        page_ids = [
            row[0]
            for row in conn.execute(
                "SELECT v.version_id FROM pages p "
                "JOIN page_versions v ON v.version_id = p.current_version_id "
                "WHERE p.status = 'active' AND NOT EXISTS ("
                "SELECT 1 FROM page_chunks c WHERE c.version_id = v.version_id)"
            )
        ]
        session_ids = [
            row[0]
            for row in conn.execute(
                "SELECT v.version_id FROM session_events e "
                "JOIN session_event_versions v ON v.version_id = e.current_version_id "
                "WHERE e.active = 1 AND NOT EXISTS ("
                "SELECT 1 FROM session_chunks c WHERE c.version_id = v.version_id)"
            )
        ]
        # New chunks get their full-text rows on insert, so an index only drifts from its
        # chunks after outside damage. The docsize table has one row per indexed chunk.
        drifted = [
            kind
            for kind in ("page", "session")
            if conn.execute(f"SELECT count(*) FROM {kind}_chunks").fetchone()[0]
            != conn.execute(f"SELECT count(*) FROM {kind}_fts_docsize").fetchone()[0]
        ]
        return page_ids, session_ids, drifted

    def repair_search_indexes(self) -> tuple[int, int]:
        # Check on a read connection first: on a large store the scan takes seconds, and the
        # write lock would make every concurrent import or MCP write time out.
        with self.connection() as conn:
            if not any(self._search_repairs(conn)):
                return 0, 0
        with self.connection(write=True) as conn:
            page_ids, session_ids, drifted = self._search_repairs(conn)
            if drifted:
                for kind in drifted:
                    clear_search_index(conn, kind)
                page_ids, session_ids, _ = self._search_repairs(conn)
            for kind, version_ids, source in (
                ("page", page_ids, "SELECT content_text FROM page_versions WHERE version_id = ?"),
                ("session", session_ids, "SELECT content FROM session_event_versions WHERE version_id = ?"),
            ):
                for version_id in version_ids:
                    text = conn.execute(source, (version_id,)).fetchone()[0]
                    _insert_chunks(conn, kind, version_id, text)
        return len(page_ids), len(session_ids)

    def ingest_session(self, record: SessionRecord) -> IngestResult:
        stable_id = str(session_identity(record))
        record_hash = session_content_hash(record)
        created = updated = unchanged = 0
        timestamp = _now()
        with self.connection(write=True) as conn:
            session = conn.execute(
                "SELECT session_id, current_hash FROM sessions "
                "WHERE harness = ? AND external_id = ?",
                (record.harness, record.external_id),
            ).fetchone()
            if session and session["current_hash"] == record_hash:
                return IngestResult(0, 0, len(record.events))
            if session:
                stable_id = session["session_id"]
                conn.execute(
                    "UPDATE sessions SET user_id = ?, agent = ?, workspace = ?, "
                    "started_at = ?, source_updated_at = ?, page_path = ?, title = ?, "
                    "metadata = ?, current_hash = ?, updated_at = ? WHERE session_id = ?",
                    (
                        record.user_id,
                        record.agent,
                        record.workspace,
                        record.started_at,
                        record.updated_at,
                        session_page_path(record),
                        session_title(record),
                        _json(record.metadata),
                        record_hash,
                        timestamp,
                        stable_id,
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO sessions("
                    "session_id, harness, external_id, user_id, agent, workspace, "
                    "started_at, source_updated_at, page_path, title, metadata, current_hash, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        stable_id,
                        record.harness,
                        record.external_id,
                        record.user_id,
                        record.agent,
                        record.workspace,
                        record.started_at,
                        record.updated_at,
                        session_page_path(record),
                        session_title(record),
                        _json(record.metadata),
                        record_hash,
                        timestamp,
                        timestamp,
                    ),
                )
            active_ids: list[str] = []
            for position, event in enumerate(record.events):
                active_ids.append(event.external_id)
                event_id = str(uuid5(session_identity(record), event.external_id))
                event_hash = canonical_hash(event.to_dict())
                existing = conn.execute(
                    "SELECT e.event_id, v.version, v.content_hash "
                    "FROM session_events e LEFT JOIN session_event_versions v "
                    "ON v.version_id = e.current_version_id "
                    "WHERE e.session_id = ? AND e.external_id = ?",
                    (stable_id, event.external_id),
                ).fetchone()
                if existing and existing["content_hash"] == event_hash:
                    conn.execute(
                        "UPDATE session_events SET position = ?, active = 1 WHERE event_id = ?",
                        (position, existing["event_id"]),
                    )
                    unchanged += 1
                    continue
                if existing:
                    event_id = existing["event_id"]
                    version = int(existing["version"]) + 1
                    updated += 1
                else:
                    version = 1
                    created += 1
                    conn.execute(
                        "INSERT INTO session_events(event_id, session_id, external_id, position) "
                        "VALUES (?, ?, ?, ?)",
                        (event_id, stable_id, event.external_id, position),
                    )
                version_id = str(uuid4())
                conn.execute(
                    "INSERT INTO session_event_versions("
                    "version_id, event_id, version, kind, content, metadata, "
                    "source_created_at, content_hash, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        version_id,
                        event_id,
                        version,
                        event.kind,
                        event.content,
                        _json(event.metadata),
                        event.created_at,
                        event_hash,
                        timestamp,
                    ),
                )
                conn.execute(
                    "UPDATE session_events SET position = ?, current_version_id = ?, active = 1 "
                    "WHERE event_id = ?",
                    (position, version_id, event_id),
                )
                _insert_chunks(conn, "session", version_id, event.content)
                conn.execute(
                    "INSERT INTO sync_outbox("
                    "event_id, entity_kind, entity_id, version_id, payload_hash, created_at"
                    ") VALUES (?, 'session_event_version', ?, ?, ?, ?)",
                    (str(uuid4()), event_id, version_id, event_hash, timestamp),
                )
            if active_ids:
                placeholders = ",".join("?" for _ in active_ids)
                conn.execute(
                    "UPDATE session_events SET active = 0 WHERE session_id = ? "
                    f"AND external_id NOT IN ({placeholders})",
                    (stable_id, *active_ids),
                )
            else:
                conn.execute(
                    "UPDATE session_events SET active = 0 WHERE session_id = ?",
                    (stable_id,),
                )
            self._failpoint("before_commit")
        return IngestResult(created, updated, unchanged)

    @staticmethod
    def _read_event_rows(
        conn: sqlite3.Connection,
        session_id: str,
    ) -> list[SessionEvent]:
        rows = conn.execute(
            "SELECT e.external_id, v.kind, v.content, v.source_created_at, v.metadata "
            "FROM session_events e JOIN session_event_versions v "
            "ON v.version_id = e.current_version_id "
            "WHERE e.session_id = ? AND e.active = 1 ORDER BY e.position",
            (session_id,),
        ).fetchall()
        return [
            SessionEvent(
                external_id=row["external_id"],
                kind=row["kind"],
                content=row["content"],
                created_at=row["source_created_at"],
                metadata=json.loads(row["metadata"]),
            )
            for row in rows
        ]

    def read_session_events(self, harness: str, external_id: str) -> list[SessionEvent]:
        with self.connection() as conn:
            session = conn.execute(
                "SELECT session_id FROM sessions WHERE harness = ? AND external_id = ?",
                (harness, external_id),
            ).fetchone()
            return [] if not session else self._read_event_rows(conn, session["session_id"])

    def session_event_versions(
        self,
        harness: str,
        session_external_id: str,
        event_external_id: str,
    ) -> int:
        with self.connection() as conn:
            return int(
                conn.execute(
                    "SELECT count(*) FROM session_event_versions v "
                    "JOIN session_events e ON e.event_id = v.event_id "
                    "JOIN sessions s ON s.session_id = e.session_id "
                    "WHERE s.harness = ? AND s.external_id = ? AND e.external_id = ?",
                    (harness, session_external_id, event_external_id),
                ).fetchone()[0]
            )

    def search(
        self,
        query: str,
        *,
        num_results: int = 5,
        k: int | None = None,
        freshness: str | None = "annotate",
        as_of: str | None = None,
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        validate_freshness(freshness)
        as_of_dt = (
            parse_iso_timestamp(as_of)
            if as_of is not None
            else datetime.now(timezone.utc)
        )
        limit = num_results if k is None else k
        tokens = re.findall(r"[\w-]+", query, flags=re.UNICODE)
        if not tokens:
            if project is not None:
                from wikibricks.projects import project_membership

                with self.connection() as conn:
                    project_membership(conn, project)
            return []
        match = " OR ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens)
        normalized_query = query.strip().casefold()
        unique_tokens = list(dict.fromkeys(token.casefold() for token in tokens))[:10]
        token_patterns = [f"%{escape_like(token)}%" for token in unique_tokens]
        query_pattern = f"%{escape_like(normalized_query)}%"
        meta_score_expr = " + ".join(
            "(CASE WHEN LOWER(p.path || ' ' || v.title || ' ' || v.tags) LIKE ? ESCAPE '\\' "
            "THEN 1 ELSE 0 END)"
            for _ in unique_tokens
        )
        with self.connection() as conn:
            allowed_page_json: str | None = None
            allowed_session_json: str | None = None
            allowed_page_ids: frozenset[str] | None = None
            if project is not None:
                from wikibricks.projects import project_membership

                membership = project_membership(conn, project)
                allowed_page_ids = membership.page_ids
                if not membership.page_ids and not membership.session_ids:
                    return []
                allowed_page_json = _json(sorted(membership.page_ids))
                allowed_session_json = _json(sorted(membership.session_ids))

            page_scope_sql = (
                " AND p.page_id IN (SELECT value FROM json_each(?))"
                if allowed_page_json is not None
                else ""
            )
            session_scope_sql = (
                " AND e.session_id IN (SELECT value FROM json_each(?))"
                if allowed_session_json is not None
                else ""
            )

            params: list[Any] = [match, normalized_query]
            if allowed_page_json is not None:
                params.append(allowed_page_json)
            params.append(normalized_query)
            if allowed_page_json is not None:
                params.append(allowed_page_json)
            params.extend(token_patterns)
            params.append(normalized_query)
            if allowed_page_json is not None:
                params.append(allowed_page_json)
            params.extend([normalized_query, query_pattern, query_pattern, limit * 3, match])
            if allowed_session_json is not None:
                params.append(allowed_session_json)
            params.extend([limit * 3, limit * 3])

            rows = conn.execute(
                # bm25() cannot run inside an aggregate, so rank each chunk first.
                "WITH page_ranks AS MATERIALIZED ("
                "SELECT rowid AS chunk_id, bm25(page_fts) AS rank FROM page_fts "
                "WHERE page_fts MATCH ?), page_hits AS ("
                "SELECT p.page_id, p.path, v.title, "
                "v.page_type, v.content_text, v.tags, v.version, "
                "min(f.rank) AS relevance, 'fts' AS hit_source, "
                "v.content, p.updated_at, p.created_at "
                "FROM page_ranks f JOIN page_chunks c ON c.chunk_id = f.chunk_id "
                "JOIN page_versions v ON v.version_id = c.version_id "
                "JOIN pages p ON p.current_version_id = v.version_id "
                "WHERE p.status = 'active' "
                f"AND LOWER(p.path) != ?{page_scope_sql} GROUP BY p.page_id), exact_page_hits AS ("
                "SELECT p.page_id, p.path, v.title, v.page_type, v.content_text, "
                "v.tags, v.version, NULL AS relevance, 'exact' AS hit_source, "
                "v.content, p.updated_at, p.created_at FROM pages p "
                "JOIN page_versions v ON v.version_id = p.current_version_id "
                f"WHERE p.status = 'active' AND LOWER(p.path) = ?{page_scope_sql}), meta_candidates AS ("
                "SELECT p.page_id, p.path, v.title, v.page_type, v.content_text, "
                f"v.tags, v.version, ({meta_score_expr}) AS matched_tokens, "
                "v.content, p.updated_at, p.created_at FROM pages p "
                "JOIN page_versions v ON v.version_id = p.current_version_id "
                f"WHERE p.status = 'active' AND LOWER(p.path) != ?{page_scope_sql}), meta_page_hits AS ("
                "SELECT page_id, path, title, page_type, content_text, tags, version, "
                "CAST(matched_tokens AS REAL) AS relevance, 'meta' AS hit_source, "
                "content, updated_at, created_at "
                "FROM meta_candidates WHERE matched_tokens > 0 "
                "ORDER BY (LOWER(title) = ?) DESC, "
                "(LOWER(path) LIKE ? ESCAPE '\\' OR LOWER(title) LIKE ? ESCAPE '\\') DESC, "
                "matched_tokens DESC, path LIMIT ?), session_ranks AS MATERIALIZED ("
                "SELECT rowid AS chunk_id, bm25(session_fts) AS rank FROM session_fts "
                # A common word can match over 100,000 chunks. CROSS JOIN keeps SQLite on the
                # primary keys, and only the best sessions load their text.
                "WHERE session_fts MATCH ?), session_top AS ("
                "SELECT e.session_id, c.version_id, min(f.rank) AS relevance "
                "FROM session_ranks f CROSS JOIN session_chunks c ON c.chunk_id = f.chunk_id "
                "CROSS JOIN session_event_versions v ON v.version_id = c.version_id "
                "CROSS JOIN session_events e ON e.event_id = v.event_id "
                "AND e.current_version_id = v.version_id "
                f"WHERE e.active = 1{session_scope_sql} "
                "GROUP BY e.session_id ORDER BY relevance LIMIT ?), session_hits AS ("
                "SELECT NULL AS page_id, s.page_path, s.title, 'session', v.content, "
                "json_array('session', 'harness:' || s.harness), 1, "
                "t.relevance, 'fts' AS hit_source, "
                "NULL AS content, NULL AS updated_at, NULL AS created_at "
                "FROM session_top t JOIN session_event_versions v ON v.version_id = t.version_id "
                "JOIN sessions s ON s.session_id = t.session_id) "
                "SELECT page_id, path, title, page_type, content_text, tags, version, "
                "relevance, hit_source, content, updated_at, created_at "
                # Boosts and the session weight are applied in Python, so fetch
                # enough candidates of each kind for them to reorder.
                "FROM (SELECT * FROM (SELECT * FROM page_hits ORDER BY relevance LIMIT ?) "
                "UNION ALL SELECT * FROM exact_page_hits "
                "UNION ALL SELECT * FROM meta_page_hits "
                "UNION ALL SELECT * FROM session_hits) ORDER BY relevance",
                params,
            ).fetchall()
            best_hits: dict[str, dict[str, Any]] = {}
            trust_inputs: dict[str, tuple[str | None, str | None]] = {}
            token_total = len(unique_tokens)
            for row in rows:
                hit_source = row[8]
                if hit_source == "exact":
                    score = 1.0
                elif hit_source == "meta":
                    fraction = float(row[7] or 0.0) / token_total
                    path_lower = str(row[1]).casefold()
                    title_lower = str(row[2]).casefold()
                    if normalized_query and title_lower == normalized_query:
                        score = 0.95
                    elif normalized_query and (
                        normalized_query in path_lower or normalized_query in title_lower
                    ):
                        score = min(0.55 + 0.35 * fraction, 0.9)
                    else:
                        score = 0.4 * fraction
                else:
                    relevance = max(-float(row[7]), 0.0) if row[7] is not None else 0.0
                    score = relevance / (1 + relevance)
                    if normalized_query and (
                        normalized_query in str(row[1]).casefold()
                        or normalized_query in str(row[2]).casefold()
                    ):
                        score = min(score + 0.1, 0.99)
                if row[3] == "session":
                    score *= 0.9
                candidate = {
                    "page_id": row[0],
                    "path": row[1],
                    "title": row[2],
                    "page_type": row[3],
                    "snippet": _snippet(row[4], tokens),
                    "tags": json.loads(row[5]),
                    "version": row[6],
                    "score": float(score),
                }
                previous = best_hits.get(row[1])
                if previous is None or candidate["score"] > previous["score"]:
                    best_hits[row[1]] = candidate
                    if row[3] != "session":
                        trust_inputs[row[1]] = (row[9], row[10] or row[11])
            hits = list(best_hits.values())
            if freshness in {"annotate", "rerank"}:
                for hit in hits:
                    if hit["page_type"] == "session":
                        continue
                    raw_content, fallback_ts = trust_inputs.get(hit["path"], (None, None))
                    parsed_content = json.loads(raw_content) if raw_content else {}
                    trust = compute_page_trust(
                        parsed_content,
                        fallback_ts or as_of_dt,
                        tags=hit["tags"],
                        as_of=as_of_dt,
                    )
                    hit.update(trust)
                    if freshness == "rerank":
                        hit["score"] = float(hit["score"] * trust["effective_confidence"])

            curated_hits = [hit for hit in hits if hit["page_type"] != "session"]
            session_hits = [hit for hit in hits if hit["page_type"] == "session"]
            curated_hits.sort(key=lambda hit: (-hit["score"], hit["path"]))
            session_hits.sort(key=lambda hit: (-hit["score"], hit["path"]))

            expanded_hits: list[dict[str, Any]] = []
            if curated_hits and len(curated_hits) < limit:
                expand_budget = min(2, limit - len(curated_hits))
                seen_paths = {hit["path"] for hit in curated_hits}
                type_placeholders = ",".join("?" for _ in _HIGH_SIGNAL_LINK_TYPES)
                neighbor_scope_sql = (
                    " AND neighbor.page_id IN (SELECT value FROM json_each(?))"
                    if allowed_page_json is not None
                    else ""
                )
                for seed in curated_hits:
                    if len(expanded_hits) >= expand_budget:
                        break
                    seed_id = seed.get("page_id")
                    if not seed_id:
                        continue
                    neighbor_params: list[Any] = [
                        seed_id,
                        seed_id,
                        seed_id,
                        seed_id,
                        *_HIGH_SIGNAL_LINK_TYPES,
                    ]
                    if allowed_page_json is not None:
                        neighbor_params.append(allowed_page_json)
                    neighbor_rows = conn.execute(
                        "SELECT neighbor.page_id, neighbor.path, v.title, v.page_type, "
                        "v.content_text, v.tags, v.version, l.link_type, l.origin, "
                        "v.content, neighbor.updated_at, neighbor.created_at "
                        "FROM links l "
                        "JOIN pages neighbor ON neighbor.page_id = CASE "
                        "WHEN l.source_page_id = ? THEN l.target_page_id "
                        "ELSE l.source_page_id END "
                        "JOIN page_versions v ON v.version_id = neighbor.current_version_id "
                        "WHERE (l.source_page_id = ? OR l.target_page_id = ?) "
                        "AND neighbor.page_id <> ? "
                        "AND neighbor.status = 'active' "
                        "AND neighbor.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
                        f"AND l.link_type IN ({type_placeholders}) "
                        f"AND NOT (l.origin = 'mention' AND l.link_type = 'related'){neighbor_scope_sql}",
                        neighbor_params,
                    ).fetchall()
                    neighbor_rows.sort(
                        key=lambda r: (_LINK_TYPE_PRIORITY.get(str(r[7]), 99), str(r[1]))
                    )
                    for nrow in neighbor_rows:
                        if len(expanded_hits) >= expand_budget:
                            break
                        npath = str(nrow[1])
                        if npath in seen_paths:
                            continue
                        seen_paths.add(npath)
                        ntags = json.loads(nrow[5])
                        expanded_score = round(seed["score"] * 0.85, 6)
                        expanded_hit: dict[str, Any] = {
                            "page_id": nrow[0],
                            "path": npath,
                            "title": nrow[2],
                            "page_type": nrow[3],
                            "snippet": _snippet(nrow[4], tokens),
                            "tags": ntags,
                            "version": nrow[6],
                            "score": expanded_score,
                            "expanded_from": seed["path"],
                        }
                        if freshness in {"annotate", "rerank"}:
                            ntrust = compute_page_trust(
                                json.loads(nrow[9]) if nrow[9] else {},
                                nrow[10] or nrow[11] or as_of_dt,
                                tags=ntags,
                                as_of=as_of_dt,
                            )
                            expanded_hit.update(ntrust)
                            if freshness == "rerank":
                                expanded_hit["score"] = round(
                                    expanded_score * ntrust["effective_confidence"],
                                    6,
                                )
                        expanded_hits.append(expanded_hit)

            if expanded_hits:
                combined_curated = curated_hits + expanded_hits
                combined_curated.sort(key=lambda hit: (-hit["score"], hit["path"]))
                selected_curated = combined_curated[:limit]
                remaining = max(0, limit - len(selected_curated))
                selected = selected_curated + session_hits[:remaining]
            else:
                selected = select_hits(curated_hits + session_hits, limit)

            curated_ids = [
                hit["page_id"]
                for hit in selected
                if hit["page_type"] != "session" and hit.get("page_id")
            ]
            if curated_ids:
                id_placeholders = ",".join("?" for _ in curated_ids)
                contradiction_rows = conn.execute(
                    "SELECT l.source_page_id, src.path, l.target_page_id, tgt.path "
                    "FROM links l "
                    "JOIN pages src ON src.page_id = l.source_page_id "
                    "JOIN pages tgt ON tgt.page_id = l.target_page_id "
                    "WHERE l.link_type = 'contradicts' "
                    "AND src.status = 'active' AND tgt.status = 'active' "
                    f"AND (l.source_page_id IN ({id_placeholders}) "
                    f"OR l.target_page_id IN ({id_placeholders}))",
                    (*curated_ids, *curated_ids),
                ).fetchall()
                contradictions: dict[str, set[str]] = {}
                curated_id_set = set(curated_ids)
                for src_id, src_path, tgt_id, tgt_path in contradiction_rows:
                    if allowed_page_ids is not None and (
                        str(src_id) not in allowed_page_ids or str(tgt_id) not in allowed_page_ids
                    ):
                        continue
                    if src_id in curated_id_set and tgt_path != src_path:
                        contradictions.setdefault(src_id, set()).add(tgt_path)
                    if tgt_id in curated_id_set and src_path != tgt_path:
                        contradictions.setdefault(tgt_id, set()).add(src_path)
                for hit in selected:
                    if hit["page_type"] != "session" and hit.get("page_id") in contradictions:
                        hit["contradicted_by"] = sorted(contradictions[hit["page_id"]])

        return selected
