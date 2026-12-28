"""Bounded, read-only queries powering the local WikiBricks web views (R06, R07)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from wikibricks.continuity import build_resume_briefing, is_checkpoint_path, parse_checkpoint_markdown
from wikibricks.projects import (
    build_project_catalog,
    list_projects,
    list_unfiled_sessions,
    project_membership,
    resolve_project,
)

_TIMELINE_PAGE_SIZE = 30
_TODAY_PROJECTS_LIMIT = 4
_TODAY_CHANGES_LIMIT = 12


def normalize_utc_iso(value: str | None) -> str | None:
    """Normalize an ISO timestamp string to UTC ISO-8601, or return None if invalid."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_date_bound(value: str | None, *, end_of_day: bool = False) -> str | None:
    """Parse YYYY-MM-DD (or ISO string) into a UTC ISO bound for filtering."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if end_of_day:
            dt = dt + timedelta(days=1) - timedelta(microseconds=1)
        return dt.isoformat()
    return normalize_utc_iso(text)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _resolve_runtime(harness: str | None, agent: str | None, meta: dict[str, Any]) -> str:
    """Resolve the actual runtime name without collapsing omnigent runtimes or hiding unknowns."""
    og_h = str(meta.get("omnigent_harness") or "").strip()
    if og_h:
        return og_h
    raw_h = str(harness or "").strip()
    raw_a = str(agent or "").strip()
    if raw_h.lower() == "omnigent":
        return raw_a or "unknown"
    return raw_h or "unknown"


def harness_activity_summary(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Count distinct sessions by actual runtime with explicit unknown category and UTC dates."""
    rows = conn.execute(
        "SELECT "
        "  CASE "
        "    WHEN NULLIF(TRIM(json_extract(metadata, '$.omnigent_harness')), '') IS NOT NULL "
        "      THEN TRIM(json_extract(metadata, '$.omnigent_harness')) "
        "    WHEN LOWER(TRIM(COALESCE(harness, ''))) = 'omnigent' AND NULLIF(TRIM(agent), '') IS NOT NULL "
        "      THEN TRIM(agent) "
        "    WHEN NULLIF(TRIM(harness), '') IS NULL OR LOWER(TRIM(harness)) = 'omnigent' "
        "      THEN 'unknown' "
        "    ELSE TRIM(harness) "
        "  END AS runtime, "
        "  COUNT(DISTINCT session_id) AS session_count, "
        "  MIN(COALESCE(source_updated_at, started_at, updated_at)) AS first_at, "
        "  MAX(COALESCE(source_updated_at, started_at, updated_at)) AS last_at, "
        "  SUM(CASE WHEN source_updated_at IS NULL AND started_at IS NULL THEN 1 ELSE 0 END) AS fallback_dates "
        "FROM sessions "
        "GROUP BY runtime "
        "ORDER BY session_count DESC, runtime ASC"
    ).fetchall()
    return [
        {
            "runtime": str(row[0] or "unknown"),
            "session_count": int(row[1]),
            "first_at": normalize_utc_iso(row[2]),
            "last_at": normalize_utc_iso(row[3]),
            "uses_import_time_fallback": int(row[4] or 0) > 0,
        }
        for row in rows
    ]


def pending_review_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return bounded pending review groups and conflict counts for Today/nav/review."""
    if not (_table_exists(conn, "curation_runs") and _table_exists(conn, "curation_patches")):
        return {"pending_groups": 0, "pending_conflicts": 0, "groups": []}
    has_receipts = _table_exists(conn, "curation_receipts")
    if has_receipts:
        rows = conn.execute(
            "SELECT p.run_id, p.group_id, p.operation, p.path, p.reason, p.risk_class, r.published_at "
            "FROM curation_patches p "
            "JOIN curation_runs r ON r.run_id = p.run_id "
            "LEFT JOIN curation_receipts rc ON rc.patch_id = p.patch_id "
            "WHERE r.received_at IS NOT NULL AND r.applied_at IS NULL "
            "  AND (rc.patch_id IS NULL "
            "       OR rc.status NOT IN ('applied', 'unchanged', 'kept_local', 'skipped')) "
            "ORDER BY r.published_at DESC, p.run_id, p.group_id, p.position"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT p.run_id, p.group_id, p.operation, p.path, p.reason, p.risk_class, r.published_at "
            "FROM curation_patches p "
            "JOIN curation_runs r ON r.run_id = p.run_id "
            "WHERE r.received_at IS NOT NULL AND r.applied_at IS NULL "
            "ORDER BY r.published_at DESC, p.run_id, p.group_id, p.position"
        ).fetchall()

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row[0]), str(row[1]))
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "run_id": key[0],
                "group_id": key[1],
                "reason": str(row[4] or ""),
                "risk_class": str(row[5] or "unknown"),
                "published_at": normalize_utc_iso(row[6]),
                "patches": [],
            }
            grouped[key] = entry
        entry["patches"].append({"operation": str(row[2]), "path": str(row[3])})

    pending_conflicts = 0
    if _table_exists(conn, "curation_conflicts"):
        pending_conflicts = int(
            conn.execute(
                "SELECT count(*) FROM curation_conflicts WHERE status = 'pending'"
            ).fetchone()[0]
        )
    groups = list(grouped.values())
    return {
        "pending_groups": len(groups),
        "pending_conflicts": pending_conflicts,
        "groups": groups,
    }


def list_projects_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return resolved projects with bounded counts and latest handoff metadata plus unfiled sessions."""
    catalog = build_project_catalog(conn)
    projects = list_projects(conn, catalog=catalog)
    unfiled = list_unfiled_sessions(conn, catalog=catalog)

    # Fetch all active handoff checkpoints in ONE bounded query.
    handoff_rows = conn.execute(
        "SELECT p.path, v.title, v.version, v.content, v.created_at, v.created_by "
        "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
        "WHERE p.status = 'active' AND p.path LIKE 'projects/%/handoff'"
    ).fetchall()
    handoff_by_key: dict[str, dict[str, Any]] = {}
    for row in handoff_rows:
        parts = str(row[0]).split("/")
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "handoff":
            content = _parse_json_obj(row[3])
            parsed = parse_checkpoint_markdown(str(content.get("body") or ""))
            handoff_by_key[parts[1]] = {
                "path": str(row[0]),
                "title": str(row[1]),
                "version": int(row[2]),
                "summary": str(content.get("summary") or ""),
                "decisions": list(parsed.get("decisions") or []),
                "open_items": list(parsed.get("open_items") or []),
                "next_action": parsed.get("next_action"),
                "updated_at": normalize_utc_iso(row[4]),
                "created_by": str(row[5] or ""),
            }

    # Fetch project session stats in one pass via session_project_map (no transcript loading).
    from wikibricks.projects import session_project_map

    sess_map = session_project_map(conn, catalog=catalog)
    sess_rows = conn.execute(
        "SELECT session_id, harness, agent, COALESCE(source_updated_at, started_at, updated_at), metadata "
        "FROM sessions"
    ).fetchall()
    stats: dict[str, dict[str, Any]] = {}
    for sid, harness, agent, ts, raw_meta in sess_rows:
        res = sess_map.get(str(sid))
        if not res or not res.resolved or not res.project_key:
            continue
        pkey = res.project_key
        st = stats.setdefault(pkey, {"session_count": 0, "last_activity_at": None, "last_harness": None})
        st["session_count"] += 1
        iso_ts = normalize_utc_iso(ts)
        if iso_ts and (st["last_activity_at"] is None or iso_ts > st["last_activity_at"]):
            st["last_activity_at"] = iso_ts
            meta = _parse_json_obj(raw_meta)
            st["last_harness"] = _resolve_runtime(harness, agent, meta)

    items: list[dict[str, Any]] = []
    for info in projects:
        handoff = handoff_by_key.get(info.project_key)
        st = stats.get(info.project_key, {"session_count": 0, "last_activity_at": None, "last_harness": None})
        last_at = st["last_activity_at"]
        if handoff and handoff["updated_at"] and (last_at is None or handoff["updated_at"] > last_at):
            last_at = handoff["updated_at"]
        items.append(
            {
                "project_key": info.project_key,
                "label": info.label,
                "topic_path": info.topic_path,
                "workspaces": list(info.workspaces),
                "omnigent_server": info.omnigent_server,
                "omnigent_project_id": info.omnigent_project_id,
                "session_count": st["session_count"],
                "last_activity_at": last_at,
                "last_harness": st["last_harness"],
                "handoff": handoff,
            }
        )

    items.sort(key=lambda item: (item["last_activity_at"] or "", item["project_key"]), reverse=True)
    return {
        "projects": items,
        "unfiled": unfiled,
    }


def today_dashboard_data(store: Any) -> dict[str, Any]:
    """Build Today view data with bounded queries (no full transcript scans or global graph analytics)."""
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    with store.connection() as conn:
        projects_data = list_projects_summary(conn)
        harness_activity = harness_activity_summary(conn)
        review_data = pending_review_summary(conn)

        changed_pages = conn.execute(
            "SELECT p.path, v.title, v.page_type, v.content, v.version, v.created_at, v.created_by "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive') AND v.created_at >= ? "
            "ORDER BY v.created_at DESC LIMIT ?",
            (since, _TODAY_CHANGES_LIMIT),
        ).fetchall()

        recent_meetings = conn.execute(
            "SELECT page_path, title, COALESCE(source_updated_at, started_at, updated_at), "
            "       (source_updated_at IS NULL AND started_at IS NULL) AS is_fallback "
            "FROM sessions "
            "WHERE harness = 'meeting-notes' "
            "  AND COALESCE(source_updated_at, started_at, updated_at) >= ? "
            "ORDER BY 3 DESC LIMIT 8",
            (since,),
        ).fetchall()

        totals = conn.execute(
            "SELECT "
            "(SELECT count(*) FROM pages p JOIN page_versions v "
            " ON v.version_id = p.current_version_id WHERE p.status = 'active' "
            " AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            " AND v.page_type NOT IN ('session', 'archive')), "
            "(SELECT count(*) FROM sessions)"
        ).fetchone()

    continue_items = projects_data["projects"][:_TODAY_PROJECTS_LIMIT]
    return {
        "continue_projects": continue_items,
        "all_projects_count": len(projects_data["projects"]),
        "unfiled_count": len(projects_data["unfiled"]),
        "harness_activity": harness_activity,
        "review": review_data,
        "recent_pages": [
            {
                "path": str(row[0]),
                "title": str(row[1]),
                "page_type": str(row[2]),
                "summary": str(_parse_json_obj(row[3]).get("summary") or ""),
                "version": int(row[4]),
                "created_at": normalize_utc_iso(row[5]),
                "created_by": str(row[6] or ""),
            }
            for row in changed_pages
        ],
        "recent_meetings": [
            {
                "path": str(row[0]),
                "title": str(row[1]),
                "timestamp": normalize_utc_iso(row[2]),
                "uses_import_time_fallback": bool(row[3]),
            }
            for row in recent_meetings
        ],
        "totals": {
            "pages": int(totals[0] or 0),
            "sessions": int(totals[1] or 0),
            "projects": len(projects_data["projects"]),
        },
    }


def project_detail_data(store: Any, project_key: str) -> dict[str, Any]:
    """Assemble full scoped project detail using the exact shared resolver and resume briefing."""
    briefing = build_resume_briefing(store, project=project_key)
    with store.connection() as conn:
        resolution = resolve_project(conn, project=project_key)
        if not resolution.resolved or resolution.project_key is None:
            return {
                "status": "ambiguous" if resolution.ambiguous else "not_found",
                "resolution": resolution.to_dict(),
                "briefing": briefing,
            }
        resolved_key = resolution.project_key
        membership = project_membership(conn, resolved_key)

        scoped_pages: list[dict[str, Any]] = []
        if membership.page_ids:
            placeholders = ",".join("?" for _ in membership.page_ids)
            page_rows = conn.execute(
                "SELECT p.path, v.title, v.page_type, v.version, v.content, v.created_at, v.created_by "
                "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
                f"WHERE p.page_id IN ({placeholders}) AND p.status = 'active' "
                "ORDER BY v.created_at DESC, p.path ASC LIMIT 50",
                sorted(membership.page_ids),
            ).fetchall()
            for row in page_rows:
                if is_checkpoint_path(str(row[0])):
                    continue
                content = _parse_json_obj(row[4])
                scoped_pages.append(
                    {
                        "path": str(row[0]),
                        "title": str(row[1]),
                        "page_type": str(row[2]),
                        "version": int(row[3]),
                        "summary": str(content.get("summary") or ""),
                        "updated_at": normalize_utc_iso(row[5]),
                        "created_by": str(row[6] or ""),
                    }
                )

        scoped_sessions: list[dict[str, Any]] = []
        scoped_meetings: list[dict[str, Any]] = []
        if membership.session_ids:
            placeholders = ",".join("?" for _ in membership.session_ids)
            sess_rows = conn.execute(
                "SELECT session_id, external_id, harness, page_path, title, workspace, "
                "       COALESCE(source_updated_at, started_at, updated_at), "
                "       (source_updated_at IS NULL AND started_at IS NULL) AS is_fallback, metadata, agent "
                f"FROM sessions WHERE session_id IN ({placeholders}) "
                "ORDER BY 7 DESC, session_id ASC LIMIT 50",
                sorted(membership.session_ids),
            ).fetchall()
            for row in sess_rows:
                meta = _parse_json_obj(row[8])
                runtime = _resolve_runtime(row[2], row[9], meta)
                item = {
                    "session_id": str(row[0]),
                    "external_id": str(row[1] or ""),
                    "harness": str(row[2] or "unknown"),
                    "runtime": runtime,
                    "path": str(row[3]),
                    "title": str(row[4] or row[1] or row[0]),
                    "workspace": str(row[5]) if row[5] else None,
                    "timestamp": normalize_utc_iso(row[6]),
                    "uses_import_time_fallback": bool(row[7]),
                    "omnigent_server": meta.get("omnigent_server"),
                }
                if row[2] == "meeting-notes":
                    scoped_meetings.append(item)
                else:
                    scoped_sessions.append(item)

    return {
        "status": "ok",
        "project_key": resolved_key,
        "resolution": resolution.to_dict(),
        "briefing": briefing,
        "pages": scoped_pages,
        "sessions": scoped_sessions,
        "meetings": scoped_meetings,
    }


def page_evidence_data(conn: sqlite3.Connection, page: Mapping[str, Any]) -> dict[str, Any]:
    """Build 'How did we learn this?' evidence attribution without scanning transcript bodies."""
    page_path = str(page["path"])
    version = int(page["version"])
    updated_at = normalize_utc_iso(page.get("updated_at") or page.get("created_at"))
    created_by = str(page.get("created_by") or "unknown")

    # 1. Explicit citations: source_ids on current version + manual/cites outgoing links.
    raw_source_ids = list(page.get("source_ids") or [])
    if not raw_source_ids:
        src_row = conn.execute(
            "SELECT v.source_ids FROM pages p "
            "JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.path = ?",
            (page_path,),
        ).fetchone()
        if src_row and src_row[0]:
            raw_source_ids = _parse_json_list(src_row[0])
    explicit_items: list[dict[str, Any]] = []
    seen_explicit: set[str] = set()

    # Lookup sessions and pages matching cited source_ids in bounded queries.
    session_lookup: dict[str, dict[str, Any]] = {}
    page_lookup: dict[str, dict[str, Any]] = {}
    if raw_source_ids:
        cleaned_ids = [str(sid).strip() for sid in raw_source_ids if str(sid).strip()]
        stripped_session_ids = [
            sid[len("session:") :] if sid.startswith("session:") else sid for sid in cleaned_ids
        ]
        all_candidates = sorted(set(cleaned_ids + stripped_session_ids))
        placeholders = ",".join("?" for _ in all_candidates)
        for row in conn.execute(
            "SELECT session_id, external_id, harness, page_path, title, "
            "       COALESCE(source_updated_at, started_at, updated_at), "
            "       (source_updated_at IS NULL AND started_at IS NULL) AS is_fallback, metadata, agent "
            f"FROM sessions WHERE session_id IN ({placeholders}) "
            f"   OR external_id IN ({placeholders}) OR page_path IN ({placeholders})",
            all_candidates + all_candidates + all_candidates,
        ).fetchall():
            meta = _parse_json_obj(row[7])
            info = {
                "kind": "meeting" if row[2] == "meeting-notes" else "session",
                "path": str(row[3]),
                "title": str(row[4] or row[1] or row[0]),
                "runtime": _resolve_runtime(row[2], row[8], meta),
                "timestamp": normalize_utc_iso(row[5]),
                "uses_import_time_fallback": bool(row[6]),
                "available": True,
            }
            session_lookup[str(row[0])] = info
            session_lookup[f"session:{row[0]}"] = info
            if row[1]:
                session_lookup[str(row[1])] = info
                session_lookup[f"session:{row[1]}"] = info
            session_lookup[str(row[3])] = info

        for row in conn.execute(
            "SELECT p.path, v.title, v.page_type, v.created_at "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            f"WHERE p.status = 'active' AND p.path IN ({placeholders})",
            all_candidates,
        ).fetchall():
            page_lookup[str(row[0])] = {
                "kind": "page",
                "path": str(row[0]),
                "title": str(row[1]),
                "runtime": str(row[2]),
                "timestamp": normalize_utc_iso(row[3]),
                "uses_import_time_fallback": False,
                "available": True,
            }

        for sid in cleaned_ids:
            if sid in seen_explicit:
                continue
            seen_explicit.add(sid)
            bare = sid[len("session:") :] if sid.startswith("session:") else sid
            match = session_lookup.get(sid) or session_lookup.get(bare) or page_lookup.get(sid)
            if match is not None:
                explicit_items.append(
                    {
                        "ref": sid,
                        "attribution": "explicit_citation",
                        **match,
                    }
                )
            else:
                explicit_items.append(
                    {
                        "ref": sid,
                        "attribution": "explicit_citation",
                        "kind": "session" if sid.startswith("session:") else "source",
                        "path": None,
                        "title": sid,
                        "runtime": "unknown",
                        "timestamp": None,
                        "uses_import_time_fallback": False,
                        "available": False,
                    }
                )

    # Also include explicit 'cites' outgoing links.
    link_rows = conn.execute(
        "SELECT tgt.path, v.title, l.link_type, l.origin, v.created_at "
        "FROM links l "
        "JOIN pages src ON src.page_id = l.source_page_id "
        "JOIN pages tgt ON tgt.page_id = l.target_page_id "
        "JOIN page_versions v ON v.version_id = tgt.current_version_id "
        "WHERE src.path = ? AND tgt.status = 'active' "
        "ORDER BY tgt.path ASC LIMIT 50",
        (page_path,),
    ).fetchall()

    inferred_items: list[dict[str, Any]] = []
    for tgt_path, tgt_title, link_type, origin, tgt_ts in link_rows:
        tgt_path_s = str(tgt_path)
        if link_type == "cites" and origin in {"manual", "extracted", "checkpoint"}:
            if tgt_path_s not in seen_explicit:
                seen_explicit.add(tgt_path_s)
                explicit_items.append(
                    {
                        "ref": tgt_path_s,
                        "attribution": "explicit_citation",
                        "kind": "page",
                        "path": tgt_path_s,
                        "title": str(tgt_title),
                        "runtime": str(origin),
                        "timestamp": normalize_utc_iso(tgt_ts),
                        "uses_import_time_fallback": False,
                        "available": True,
                    }
                )
        elif origin not in {"manual", "checkpoint"}:
            inferred_items.append(
                {
                    "ref": tgt_path_s,
                    "attribution": "inferred_association",
                    "kind": "page",
                    "path": tgt_path_s,
                    "title": str(tgt_title),
                    "runtime": f"{link_type} ({origin})",
                    "timestamp": normalize_utc_iso(tgt_ts),
                    "uses_import_time_fallback": False,
                    "available": True,
                }
            )

    # Also include inferred topic-routed sessions from session_topics (if table exists).
    if _table_exists(conn, "session_topics"):
        topic_sess_rows = conn.execute(
            "SELECT s.session_id, s.page_path, s.title, s.harness, "
            "       COALESCE(s.source_updated_at, s.started_at, s.updated_at), "
            "       (s.source_updated_at IS NULL AND s.started_at IS NULL), s.metadata, s.agent "
            "FROM session_topics st JOIN sessions s ON s.session_id = st.session_id "
            "WHERE st.page_path = ? ORDER BY 5 DESC, s.session_id ASC LIMIT 10",
            (page_path,),
        ).fetchall()
        for row in topic_sess_rows:
            spath = str(row[1])
            if spath in seen_explicit or str(row[0]) in seen_explicit:
                continue
            meta = _parse_json_obj(row[6])
            inferred_items.append(
                {
                    "ref": spath,
                    "attribution": "inferred_association",
                    "kind": "meeting" if row[3] == "meeting-notes" else "session",
                    "path": spath,
                    "title": str(row[2] or spath),
                    "runtime": _resolve_runtime(row[3], row[7], meta),
                    "timestamp": normalize_utc_iso(row[4]),
                    "uses_import_time_fallback": bool(row[5]),
                    "available": True,
                }
            )

    return {
        "page_path": page_path,
        "version": version,
        "updated_at": updated_at,
        "created_by": created_by,
        "explicit": explicit_items,
        "inferred": inferred_items,
        "note": (
            "Explicit citations come from version source_ids and explicit cites links. "
            "Inferred associations come from automated links or topic routing. "
            "Search queries are never treated as authorship evidence."
        ),
    }


def query_timeline(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    harness: str | None = None,
    event_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    before_ts: str | None = None,
    before_type: str | None = None,
    before_id: str | None = None,
    page_size: int = _TIMELINE_PAGE_SIZE,
) -> dict[str, Any]:
    """Unified, deterministically paginated timeline by (timestamp DESC, type ASC, stable_id ASC)."""
    page_size = max(1, min(int(page_size), 100))
    since_iso = parse_date_bound(since, end_of_day=False)
    until_iso = parse_date_bound(until, end_of_day=True)
    cursor_ts = normalize_utc_iso(before_ts) if before_ts else None
    cursor_type = (before_type or "").strip() if cursor_ts else None
    cursor_id = (before_id or "").strip() if cursor_ts else None

    filter_project = (project or "").strip() or None
    filter_harness = (harness or "").strip() or None
    filter_type = (event_type or "").strip() or None

    allowed_page_ids: frozenset[str] | None = None
    allowed_session_ids: frozenset[str] | None = None
    allowed_page_paths: frozenset[str] | None = None
    resolved_project_key: str | None = None

    if filter_project:
        res = resolve_project(conn, project=filter_project)
        if res.resolved and res.project_key is not None:
            resolved_project_key = res.project_key
            mem = project_membership(conn, resolved_project_key)
            allowed_page_ids = mem.page_ids
            allowed_session_ids = mem.session_ids
            allowed_page_paths = mem.page_paths
        else:
            return {
                "items": [],
                "has_more": False,
                "next_cursor": None,
                "filters": {
                    "project": filter_project,
                    "harness": filter_harness,
                    "type": filter_type,
                    "since": since or "",
                    "until": until or "",
                },
                "available_projects": [p.to_dict() for p in list_projects(conn)],
                "available_harnesses": [h["runtime"] for h in harness_activity_summary(conn)],
            }

    events: list[dict[str, Any]] = []

    def _matches_window(ts: str | None, etype: str, sid: str) -> bool:
        if ts is None:
            return False
        if since_iso and ts < since_iso:
            return False
        if until_iso and ts > until_iso:
            return False
        if cursor_ts is not None and cursor_type is not None and cursor_id is not None:
            # Descending by ts, ascending by type, ascending by stable_id:
            # Keep strictly AFTER cursor in that exact sort order.
            if ts > cursor_ts:
                return False
            if ts == cursor_ts and (etype, sid) <= (cursor_type, cursor_id):
                return False
        return True

    # 1. Sessions and meetings
    if filter_type in (None, "session", "meeting"):
        sess_rows = conn.execute(
            "SELECT session_id, harness, page_path, title, "
            "       COALESCE(source_updated_at, started_at, updated_at), "
            "       (source_updated_at IS NULL AND started_at IS NULL) AS is_fallback, metadata, agent "
            "FROM sessions"
        ).fetchall()
        for row in sess_rows:
            sid = str(row[0])
            if allowed_session_ids is not None and sid not in allowed_session_ids:
                continue
            raw_harness = str(row[1] or "unknown")
            etype = "meeting" if raw_harness == "meeting-notes" else "session"
            if filter_type and filter_type != etype:
                continue
            meta = _parse_json_obj(row[6])
            runtime = _resolve_runtime(raw_harness, row[7], meta)
            if filter_harness and runtime != filter_harness:
                continue
            ts = normalize_utc_iso(row[4])
            if not _matches_window(ts, etype, sid):
                continue
            events.append(
                {
                    "timestamp": ts,
                    "type": etype,
                    "stable_id": sid,
                    "title": str(row[3] or row[2]),
                    "path": str(row[2]),
                    "harness": runtime,
                    "summary": f"{'Meeting' if etype == 'meeting' else 'Session'} via {runtime}",
                    "uses_import_time_fallback": bool(row[5]),
                }
            )

    # 2. Handoffs and page versions
    if filter_type in (None, "handoff", "page"):
        ver_rows = conn.execute(
            "SELECT v.version_id, p.page_id, p.path, v.title, v.version, v.content, v.created_at, v.created_by, v.tags "
            "FROM page_versions v JOIN pages p ON p.page_id = v.page_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "  AND v.page_type NOT IN ('session', 'archive')"
        ).fetchall()
        for row in ver_rows:
            vid = str(row[0])
            pid = str(row[1])
            ppath = str(row[2])
            if allowed_page_ids is not None and pid not in allowed_page_ids:
                continue
            etype = "handoff" if is_checkpoint_path(ppath) else "page"
            if filter_type and filter_type != etype:
                continue
            tags = [str(t) for t in _parse_json_list(row[8])]
            harness_tag = next((t[len("harness:") :] for t in tags if t.startswith("harness:")), None)
            runtime = harness_tag or str(row[7] or "unknown")
            if filter_harness and runtime != filter_harness:
                continue
            ts = normalize_utc_iso(row[6])
            if not _matches_window(ts, etype, vid):
                continue
            content = _parse_json_obj(row[5])
            events.append(
                {
                    "timestamp": ts,
                    "type": etype,
                    "stable_id": vid,
                    "title": f"{row[3]} (v{row[4]})",
                    "path": ppath,
                    "harness": runtime,
                    "summary": str(content.get("summary") or f"Updated by {row[7]}"),
                    "uses_import_time_fallback": False,
                }
            )

    # 3. Review outcomes (curation_receipts)
    if filter_type in (None, "review") and _table_exists(conn, "curation_receipts"):
        rec_rows = conn.execute(
            "SELECT rc.patch_id, rc.run_id, rc.status, rc.applied_at, p.path, p.operation, p.reason "
            "FROM curation_receipts rc JOIN curation_patches p ON p.patch_id = rc.patch_id"
        ).fetchall()
        for row in rec_rows:
            patch_id = str(row[0])
            ppath = str(row[4])
            if allowed_page_paths is not None and ppath not in allowed_page_paths:
                continue
            runtime = "curation"
            if filter_harness and runtime != filter_harness:
                continue
            ts = normalize_utc_iso(row[3])
            if not _matches_window(ts, "review", patch_id):
                continue
            events.append(
                {
                    "timestamp": ts,
                    "type": "review",
                    "stable_id": patch_id,
                    "title": f"Review {row[2]}: {row[5]} {ppath}",
                    "path": ppath,
                    "harness": runtime,
                    "summary": str(row[6] or ""),
                    "uses_import_time_fallback": False,
                }
            )

    # Deterministic sort: timestamp DESC, type ASC, stable_id ASC.
    # For Python sort, reverse ts via two stable passes (first ASC by type/id, then DESC by timestamp).
    events.sort(key=lambda item: (item["type"], item["stable_id"]))
    events.sort(key=lambda item: item["timestamp"], reverse=True)

    has_more = len(events) > page_size
    page_items = events[:page_size]
    next_cursor = None
    if has_more and page_items:
        last = page_items[-1]
        next_cursor = {
            "before_ts": last["timestamp"],
            "before_type": last["type"],
            "before_id": last["stable_id"],
        }

    return {
        "items": page_items,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "filters": {
            "project": resolved_project_key or filter_project or "",
            "harness": filter_harness or "",
            "type": filter_type or "",
            "since": since or "",
            "until": until or "",
        },
        "available_projects": [p.to_dict() for p in list_projects(conn)],
        "available_harnesses": [h["runtime"] for h in harness_activity_summary(conn)],
    }


__all__ = [
    "harness_activity_summary",
    "list_projects_summary",
    "normalize_utc_iso",
    "page_evidence_data",
    "parse_date_bound",
    "pending_review_summary",
    "project_detail_data",
    "query_timeline",
    "today_dashboard_data",
]
