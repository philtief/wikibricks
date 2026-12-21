"""Full-text and trigram search across pages, sessions, and archives."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from wikibricks.storage.content import (
    compute_page_trust,
    parse_iso_timestamp,
    validate_freshness,
)

if TYPE_CHECKING:
    from wikibricks.storage.store import PostgresStore


def _snippet(text: str, tokens: list[str], *, length: int = 300) -> str:
    normalized = " ".join(str(text or "").split())
    if not tokens:
        return normalized[:length]
    expression = "|".join(re.escape(token) for token in tokens)
    match = re.search(expression, normalized, flags=re.IGNORECASE | re.UNICODE)
    if match is None:
        return normalized[:length]
    padding = max(0, (length - len(match.group(0))) // 2)
    start = max(0, match.start() - padding)
    end = min(len(normalized), start + length)
    return normalized[start:end]


class SearchRepository:
    def __init__(self, store: PostgresStore) -> None:
        self.store = store

    def query(
        self,
        query: str,
        *,
        num_results: int = 5,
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
        if not query.strip():
            if project is not None:
                from wikibricks.projects import project_membership

                with self.store.connection() as conn:
                    project_membership(conn, project)
            return []
        pattern = f"%{query}%"
        candidate_limit = num_results * 3 if freshness == "rerank" else num_results
        with self.store.connection() as conn:
            allowed_page_ids: list[str] | None = None
            allowed_session_ids: list[str] | None = None
            if project is not None:
                from wikibricks.projects import project_membership

                membership = project_membership(conn, project)
                if not membership.page_ids and not membership.session_ids:
                    return []
                allowed_page_ids = sorted(membership.page_ids)
                allowed_session_ids = sorted(membership.session_ids)
            page_scope = "AND p.page_id = ANY(%s::uuid[])" if allowed_page_ids is not None else ""
            session_scope = (
                "AND s.session_id = ANY(%s::uuid[])" if allowed_session_ids is not None else ""
            )
            archive_scope = "AND false" if project is not None else ""
            statement = f"""
            WITH q AS (SELECT websearch_to_tsquery('simple', %s) AS value),
            page_hits AS (
                SELECT p.page_id AS id, p.path, v.title, v.page_type,
                       v.content_text, v.tags, v.version,
                       GREATEST(
                           CASE WHEN p.path = %s THEN 10.0 ELSE 0.0 END,
                           similarity(p.path, %s) * 3.0,
                           similarity(v.title, %s) * 2.0,
                           COALESCE(max(ts_rank_cd(c.search_vector, q.value)), 0.0)
                       ) AS score,
                       v.content,
                       COALESCE(p.updated_at, p.created_at) AS fallback_ts
                FROM pages p
                JOIN page_versions v ON v.version_id = p.current_version_id
                LEFT JOIN page_search_chunks c ON c.version_id = v.version_id
                CROSS JOIN q
                WHERE p.status = 'active'
                  {page_scope}
                  AND (
                    p.path ILIKE %s
                    OR v.title ILIKE %s
                    OR c.search_vector @@ q.value
                  )
                GROUP BY p.page_id, p.path, v.title, v.page_type,
                         v.content_text, v.tags, v.version, v.content,
                         p.updated_at, p.created_at
            ),
            session_hits AS (
                SELECT s.session_id AS id, s.page_path AS path, s.title,
                       'session'::text AS page_type, min(v.content) AS content_text,
                       ARRAY['session', 'harness:' || s.harness]::text[] AS tags,
                       1 AS version,
                       GREATEST(
                           CASE WHEN s.page_path = %s THEN 10.0 ELSE 0.0 END,
                           similarity(s.page_path, %s) * 3.0,
                           similarity(s.title, %s) * 2.0,
                           COALESCE(max(ts_rank_cd(c.search_vector, q.value)), 0.0)
                       ) AS score,
                       NULL::jsonb AS content,
                       NULL::timestamptz AS fallback_ts
                FROM sessions s
                JOIN session_events e
                  ON e.session_id = s.session_id AND e.active
                JOIN session_event_versions v
                  ON v.version_id = e.current_version_id
                LEFT JOIN session_search_chunks c
                  ON c.version_id = v.version_id
                CROSS JOIN q
                WHERE (
                    s.page_path ILIKE %s
                    OR s.title ILIKE %s
                    OR c.search_vector @@ q.value
                )
                  {session_scope}
                GROUP BY s.session_id, s.page_path, s.title, s.harness
            ),
            archive_hits AS (
                SELECT NULL::uuid AS id, a.path, a.title,
                       'archive'::text AS page_type, a.content_text, a.tags,
                       a.snapshot_version AS version,
                       GREATEST(
                           CASE WHEN a.path = %s THEN 9.0 ELSE 0.0 END,
                           similarity(a.path, %s) * 2.5,
                           similarity(a.title, %s) * 1.5,
                           CASE
                             WHEN to_tsvector('simple', a.content_text) @@ q.value
                             THEN ts_rank_cd(
                               to_tsvector('simple', a.content_text),
                               q.value
                             ) - 0.25
                             ELSE 0.0
                           END
                       ) AS score,
                       a.content,
                       a.imported_at AS fallback_ts
                FROM archive_pages a CROSS JOIN q
                WHERE (
                    a.path ILIKE %s
                    OR a.title ILIKE %s
                    OR to_tsvector('simple', a.content_text) @@ q.value
                )
                  {archive_scope}
            )
            SELECT id, path, title, page_type, content_text, tags, version, score,
                   content, fallback_ts
            FROM (
                SELECT hits.*, row_number() OVER (
                    PARTITION BY (page_type = 'session')
                    ORDER BY score DESC, path
                ) AS kind_rank
                FROM (
                    SELECT * FROM page_hits
                    UNION ALL SELECT * FROM session_hits
                    UNION ALL SELECT * FROM archive_hits
                ) hits
            ) ranked
            WHERE kind_rank <= %s
            ORDER BY score DESC, path
        """
            params_list: list[Any] = [query, query, query, query]
            if allowed_page_ids is not None:
                params_list.append(allowed_page_ids)
            params_list.extend([pattern, pattern, query, query, query, pattern, pattern])
            if allowed_session_ids is not None:
                params_list.append(allowed_session_ids)
            params_list.extend([query, query, query, pattern, pattern, candidate_limit])
            rows = conn.execute(statement, tuple(params_list)).fetchall()
        tokens = re.findall(r"[\w-]+", query, flags=re.UNICODE)
        hits: list[dict[str, Any]] = []
        for row in rows:
            tags = list(row[5] or [])
            hit: dict[str, Any] = {
                "page_id": str(row[0]) if row[0] is not None else None,
                "path": row[1],
                "title": row[2],
                "page_type": row[3],
                "snippet": _snippet(row[4], tokens),
                "tags": tags,
                "version": row[6],
                "score": float(row[7]),
            }
            if row[3] != "session" and freshness in {"annotate", "rerank"}:
                trust = compute_page_trust(
                    row[8] if isinstance(row[8], dict) else {},
                    row[9] or as_of_dt,
                    tags=tags,
                    as_of=as_of_dt,
                )
                hit.update(trust)
                if freshness == "rerank":
                    hit["score"] = float(hit["score"] * trust["effective_confidence"])
            hits.append(hit)
        if freshness == "rerank":
            curated = [hit for hit in hits if hit["page_type"] != "session"]
            sessions = [hit for hit in hits if hit["page_type"] == "session"]
            curated.sort(key=lambda hit: (-hit["score"], hit["path"]))
            hits = curated + sessions
        return select_hits(hits, num_results)


def select_hits(hits: list[dict[str, Any]], num_results: int) -> list[dict[str, Any]]:
    """Return curated pages first, then sessions; each kind may fill the other's gap."""
    sessions = [hit for hit in hits if hit["page_type"] == "session"]
    pages = [hit for hit in hits if hit["page_type"] != "session"]
    page_slots = min(len(pages), num_results - min(len(sessions), num_results // 2))
    session_slots = min(len(sessions), num_results - page_slots)
    return pages[:page_slots] + sessions[:session_slots]
