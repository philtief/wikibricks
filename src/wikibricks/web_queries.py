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
MAX_FOCUSED_GRAPH_NODES = 40
_MAX_GRAPH_CANDIDATE_SCAN = 500
_STALE_PAGE_DAYS = 90.0

_VALID_GRAPH_KINDS = frozenset(
    {
        "all",
        "page",
        "handoff",
        "session",
        "meeting",
        "contradicts",
        "cites",
        "extends",
        "supersedes",
        "related",
    }
)
_VALID_GRAPH_CONFIDENCE = frozenset({"all", "explicit", "inferred", "contradicts"})
_LINK_TYPE_KINDS = frozenset({"contradicts", "cites", "extends", "supersedes", "related"})
_NODE_TYPE_KINDS = frozenset({"page", "handoff", "session", "meeting"})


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
                    "resumable": bool(
                        row[2] == "omnigent"
                        and meta.get("omnigent_server")
                        and not meta.get("history_only")
                        and not meta.get("archived")
                    ),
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


def _clamp_depth(raw: str | int | None, *, default: int = 1) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(2, val))


def _classify_edge_confidence(
    link_type: str,
    origin: str,
    metadata: Mapping[str, Any],
) -> tuple[str, str]:
    """Return (confidence_bucket, display_tier) distinct from page freshness."""
    if link_type == "contradicts":
        return "contradicts", "CONTRADICTS"
    origin_l = origin.lower().strip()
    if origin_l in {"manual", "extracted", "checkpoint", "explicit_citation"}:
        return "explicit", "EXPLICIT"
    conf = metadata.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool):
        if conf >= 0.8 and origin_l not in {"mention", "local-curator", "inferred", "curation"}:
            return "explicit", "EXPLICIT"
        if conf < 0.5:
            return "inferred", "AMBIGUOUS"
        return "inferred", "INFERRED"
    if origin_l == "mention":
        return "inferred", "AMBIGUOUS"
    return "inferred", "INFERRED"


def _honest_edge_created_at(raw_created_at: Any, metadata: Mapping[str, Any]) -> str | None:
    """Return edge creation UTC ISO only when it reflects creation, not a rebuild or page edit."""
    if metadata.get("rebuilt") or metadata.get("rebuilt_at") or metadata.get("migrated_from"):
        return None
    if not raw_created_at or not str(raw_created_at).strip():
        return None
    return normalize_utc_iso(str(raw_created_at))


def _page_freshness(
    updated_at: str | None,
    *,
    now: datetime,
    changed_since_iso: str | None,
) -> tuple[str, float | None]:
    """Return (freshness_state, age_days) distinct from link confidence."""
    if not updated_at:
        return "unknown", None
    try:
        dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    except ValueError:
        return "unknown", None
    if age_days > _STALE_PAGE_DAYS:
        return "stale", round(age_days, 1)
    if changed_since_iso and updated_at >= changed_since_iso:
        return "updated", round(age_days, 1)
    return "fresh", round(age_days, 1)


def _node_kind(page_type: str, path: str, session_harness: str | None) -> str:
    if is_checkpoint_path(path):
        return "handoff"
    if page_type == "session":
        return "meeting" if session_harness == "meeting-notes" else "session"
    return "page"


def focused_graph_data(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    focus: str | None = None,
    depth: str | int | None = None,
    kind: str | None = None,
    harness: str | None = None,
    since: str | None = None,
    confidence: str | None = None,
    changed_since: str | None = None,
    max_nodes: int = MAX_FOCUSED_GRAPH_NODES,
) -> dict[str, Any]:
    """Build a bounded, scoped, deterministic project/page neighborhood graph (R08).

    Scope is enforced BEFORE expansion so a dense hub cannot bypass project scope.
    Nodes are capped at `max_nodes` (40 by default) with explicit truncation reporting.
    Edge creation timestamps are strictly from `links.created_at` (never page edit times).
    """
    clamped_depth = _clamp_depth(depth, default=1)
    norm_kind = (kind or "all").strip().lower()
    if norm_kind not in _VALID_GRAPH_KINDS:
        norm_kind = "all"
    norm_conf = (confidence or "all").strip().lower()
    if norm_conf not in _VALID_GRAPH_CONFIDENCE:
        norm_conf = "all"
    norm_harness = (harness or "").strip()
    norm_project = (project or "").strip()
    norm_focus = (focus or "").strip().strip("/")
    since_iso = parse_date_bound(since, end_of_day=False)
    changed_since_iso = parse_date_bound(changed_since, end_of_day=False)
    cap = max(1, min(MAX_FOCUSED_GRAPH_NODES, int(max_nodes)))

    available_projects = [p.to_dict() for p in list_projects(conn)]
    available_harnesses = [h["runtime"] for h in harness_activity_summary(conn)]
    filters_out = {
        "project": norm_project,
        "focus": norm_focus,
        "depth": clamped_depth,
        "kind": norm_kind,
        "harness": norm_harness,
        "since": since or "",
        "confidence": norm_conf,
        "changed_since": changed_since or "",
    }

    def _empty_result(status: str, message: str = "", candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "status": status,
            "message": message,
            "candidates": candidates or [],
            "project": None,
            "focus_path": norm_focus or None,
            "nodes": [],
            "edges": [],
            "total_candidates": 0,
            "truncated": False,
            "omitted_count": 0,
            "selected_node": None,
            "filters": filters_out,
            "available_projects": available_projects,
            "available_harnesses": available_harnesses,
        }

    # 1. Resolve project scope BEFORE any traversal so no hub can bypass scope.
    allowed_page_ids: set[str] | None = None
    allowed_session_ids: set[str] | None = None
    project_identity: dict[str, Any] | None = None
    project_topic_path: str | None = None
    if norm_project:
        res = resolve_project(conn, project=norm_project)
        if res.status == "ambiguous":
            return _empty_result(
                "ambiguous",
                f"Project {norm_project!r} is ambiguous; select a specific project key.",
                [c.to_dict() for c in res.candidates],
            )
        if not res.resolved or res.project_key is None:
            return _empty_result("not_found", f"Project {norm_project!r} was not found.")
        project_identity = res.to_dict()
        project_topic_path = res.topic_path
        filters_out["project"] = res.project_key
        membership = project_membership(conn, res.project_key)
        allowed_page_ids = set(membership.page_ids)
        allowed_session_ids = set(membership.session_ids)

    # 2. Load session runtime metadata for evidence nodes (bounded lookup, no transcript bodies).
    session_by_path: dict[str, dict[str, Any]] = {}
    session_by_ref: dict[str, str] = {}
    for srow in conn.execute(
        "SELECT session_id, external_id, harness, page_path, title, "
        "       COALESCE(source_updated_at, started_at, updated_at), "
        "       (source_updated_at IS NULL AND started_at IS NULL), metadata, agent "
        "FROM sessions"
    ).fetchall():
        sid = str(srow[0])
        if allowed_session_ids is not None and sid not in allowed_session_ids:
            continue
        meta = _parse_json_obj(srow[7])
        raw_h = str(srow[2] or "").strip()
        runtime = _resolve_runtime(raw_h, srow[8], meta)
        spath = str(srow[3])
        session_by_path[spath] = {
            "session_id": sid,
            "external_id": str(srow[1] or ""),
            "harness": raw_h,
            "title": str(srow[4] or srow[1] or sid),
            "runtime": runtime,
            "timestamp": normalize_utc_iso(srow[5]),
            "uses_import_time_fallback": bool(srow[6]),
        }
        session_by_ref[sid] = spath
        session_by_ref[f"session:{sid}"] = spath
        if srow[1]:
            session_by_ref[str(srow[1])] = spath
            session_by_ref[f"session:{srow[1]}"] = spath
        session_by_ref[spath] = spath

    # 3. Load scoped candidate pages + scoped session evidence nodes (no transcript bodies).
    now = datetime.now(timezone.utc)
    include_session_nodes = (
        norm_kind in {"all", "session", "meeting"}
        or bool(norm_harness)
        or norm_focus in session_by_path
    )
    if allowed_page_ids is not None:
        if allowed_page_ids:
            ph = ",".join("?" for _ in allowed_page_ids)
            page_rows = conn.execute(
                "SELECT p.page_id, p.path, v.title, v.page_type, p.updated_at, v.created_at, "
                "       v.version, v.created_by, v.source_ids, v.content "
                "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
                f"WHERE p.status = 'active' AND p.page_id IN ({ph}) "
                "  AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
                "  AND v.page_type <> 'archive' "
                "ORDER BY p.path ASC",
                sorted(allowed_page_ids),
            ).fetchall()
        else:
            page_rows = []
    else:
        page_rows = conn.execute(
            "SELECT p.page_id, p.path, v.title, v.page_type, p.updated_at, v.created_at, "
            "       v.version, v.created_by, v.source_ids, v.content "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "  AND v.page_type <> 'archive' "
            "ORDER BY p.path ASC"
        ).fetchall()

    pages_by_id: dict[str, dict[str, Any]] = {}
    pages_by_path: dict[str, dict[str, Any]] = {}
    for row in page_rows:
        pid, ppath, title, ptype = str(row[0]), str(row[1]), str(row[2]), str(row[3])
        if ptype == "session" and not include_session_nodes and ppath != norm_focus:
            continue
        sinfo = session_by_path.get(ppath)
        ts = (sinfo["timestamp"] if sinfo else None) or normalize_utc_iso(row[4] or row[5])
        freshness, age_days = _page_freshness(ts, now=now, changed_since_iso=changed_since_iso)
        content_obj = _parse_json_obj(row[9])
        nkind = _node_kind(ptype, ppath, sinfo["harness"] if sinfo else None)
        node = {
            "page_id": pid,
            "path": ppath,
            "title": title,
            "page_type": ptype,
            "node_kind": nkind,
            "runtime": sinfo["runtime"] if sinfo else None,
            "updated_at": ts,
            "uses_import_time_fallback": bool(sinfo["uses_import_time_fallback"]) if sinfo else False,
            "freshness": freshness,
            "age_days": age_days,
            "version": int(row[6]),
            "created_by": str(row[7] or "unknown"),
            "summary": str(content_obj.get("summary") or ""),
            "source_ids": _parse_json_list(row[8]),
        }
        pages_by_id[pid] = node
        pages_by_path[ppath] = node

    if include_session_nodes:
        for spath, sinfo in sorted(session_by_path.items()):
            if spath in pages_by_path:
                continue
            ts = sinfo["timestamp"]
            freshness, age_days = _page_freshness(ts, now=now, changed_since_iso=changed_since_iso)
            nkind = "meeting" if sinfo["harness"] == "meeting-notes" else "session"
            node = {
                "page_id": sinfo["session_id"],
                "path": spath,
                "title": sinfo["title"],
                "page_type": "session",
                "node_kind": nkind,
                "runtime": sinfo["runtime"],
                "updated_at": ts,
                "uses_import_time_fallback": bool(sinfo["uses_import_time_fallback"]),
                "freshness": freshness,
                "age_days": age_days,
                "version": 1,
                "created_by": sinfo["runtime"],
                "summary": f"Recorded {nkind} ({sinfo['runtime']})",
                "source_ids": [],
            }
            pages_by_path[spath] = node

    if allowed_page_ids is not None and not pages_by_path:
        return {
            **_empty_result("ok", "No pages recorded for this project yet."),
            "project": project_identity,
        }

    # Validate explicit focus path against project scope!
    if norm_focus:
        if norm_focus not in pages_by_path:
            if allowed_page_ids is not None:
                exists_outside = conn.execute(
                    "SELECT 1 FROM pages WHERE path = ? AND status = 'active'",
                    (norm_focus,),
                ).fetchone()
                if exists_outside is not None:
                    return {
                        **_empty_result(
                            "out_of_scope",
                            f"Page {norm_focus!r} is outside project {filters_out['project']!r}.",
                        ),
                        "project": project_identity,
                    }
            return {
                **_empty_result("not_found", f"Focus page {norm_focus!r} was not found."),
                "project": project_identity,
            }

    # 4. Load scoped edges strictly between pages in pages_by_id (pre-scoped!).
    scoped_ids = sorted(pages_by_id.keys())
    raw_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str]] = set()
    if scoped_ids:
        ph = ",".join("?" for _ in scoped_ids)
        link_rows = conn.execute(
            "SELECT l.source_page_id, l.target_page_id, l.link_type, l.origin, l.metadata, l.created_at "
            "FROM links l "
            f"WHERE l.source_page_id IN ({ph}) AND l.target_page_id IN ({ph}) "
            "ORDER BY l.source_page_id ASC, l.target_page_id ASC, l.link_type ASC",
            scoped_ids + scoped_ids,
        ).fetchall()
        for src_id, tgt_id, ltype, origin, meta_raw, created_raw in link_rows:
            src_n = pages_by_id.get(str(src_id))
            tgt_n = pages_by_id.get(str(tgt_id))
            if not src_n or not tgt_n or src_n["path"] == tgt_n["path"]:
                continue
            ekey = (src_n["path"], tgt_n["path"], str(ltype))
            if ekey in seen_edge_keys:
                continue
            seen_edge_keys.add(ekey)
            meta = _parse_json_obj(meta_raw)
            conf_bucket, tier_label = _classify_edge_confidence(str(ltype), str(origin), meta)
            edge_ts = _honest_edge_created_at(created_raw, meta)
            raw_edges.append(
                {
                    "source_path": src_n["path"],
                    "target_path": tgt_n["path"],
                    "link_type": str(ltype),
                    "origin": str(origin),
                    "confidence_bucket": conf_bucket,
                    "confidence_tier": tier_label,
                    "created_at": edge_ts,
                    "date_known": edge_ts is not None,
                    "is_new": bool(changed_since_iso and edge_ts and edge_ts >= changed_since_iso),
                }
            )

    # Also add explicit citation edges from curated page source_ids -> scoped session/meeting pages.
    if include_session_nodes:
        for node in pages_by_path.values():
            if node["page_type"] == "session":
                continue
            for sid in node["source_ids"]:
                target_path = session_by_ref.get(str(sid).strip())
                if not target_path or target_path not in pages_by_path or target_path == node["path"]:
                    continue
                ekey = (node["path"], target_path, "cites")
                if ekey in seen_edge_keys:
                    continue
                seen_edge_keys.add(ekey)
                raw_edges.append(
                    {
                        "source_path": node["path"],
                        "target_path": target_path,
                        "link_type": "cites",
                        "origin": "explicit_citation",
                        "confidence_bucket": "explicit",
                        "confidence_tier": "EXPLICIT",
                        "created_at": None,
                        "date_known": False,
                        "is_new": False,
                    }
                )

    # 5. Apply edge & node filters.
    def _edge_matches(edge: dict[str, Any]) -> bool:
        if norm_kind in _LINK_TYPE_KINDS and edge["link_type"] != norm_kind:
            return False
        if norm_conf == "explicit" and edge["confidence_bucket"] != "explicit":
            return False
        if norm_conf == "inferred" and edge["confidence_bucket"] != "inferred":
            return False
        if norm_conf == "contradicts" and edge["confidence_bucket"] != "contradicts":
            return False
        if since_iso and edge["date_known"] and edge["created_at"] < since_iso:
            return False
        return True

    def _node_matches(node: dict[str, Any], *, is_root: bool = False) -> bool:
        if is_root:
            return True
        if norm_kind in _NODE_TYPE_KINDS and node["node_kind"] != norm_kind:
            return False
        if norm_harness:
            # Keep curated/handoff nodes connected to matching harness sessions, or matching session nodes.
            if node["page_type"] == "session" and node["runtime"] != norm_harness:
                return False
        if since_iso and node["updated_at"] and node["updated_at"] < since_iso:
            return False
        return True

    filtered_edges = [e for e in raw_edges if _edge_matches(e)]

    # Build undirected adjacency for neighborhood traversal (cycle-safe, deterministic).
    adj: dict[str, list[tuple[str, dict[str, Any]]]] = {p: [] for p in pages_by_path}
    for edge in filtered_edges:
        adj[edge["source_path"]].append((edge["target_path"], edge))
        adj[edge["target_path"]].append((edge["source_path"], edge))

    # 6. Determine traversal seeds deterministically.
    seeds: list[str] = []
    if norm_focus:
        seeds = [norm_focus]
    else:
        if project_topic_path and project_topic_path in pages_by_path:
            seeds.append(project_topic_path)
        # Prefer latest handoff checkpoint as secondary root when project-scoped.
        checkpoints = sorted(
            (n for n in pages_by_path.values() if n["node_kind"] == "handoff"),
            key=lambda n: (n["updated_at"] or "", n["path"]),
            reverse=True,
        )
        for cp in checkpoints[:1]:
            if cp["path"] not in seeds:
                seeds.append(cp["path"])
        # Fill remaining roots from matching project/filtered pages ordered by (degree DESC, path ASC).
        candidates_seed = [
            n
            for n in pages_by_path.values()
            if n["path"] not in seeds and _node_matches(n)
        ]
        if norm_harness:
            # When harness filter is active without explicit focus, prioritize matching sessions & their neighbors.
            matching_sessions = [
                n for n in candidates_seed if n["page_type"] == "session" and n["runtime"] == norm_harness
            ]
            if matching_sessions:
                candidates_seed = matching_sessions + [
                    n for n in candidates_seed if n["page_type"] != "session"
                ]
        candidates_seed.sort(key=lambda n: (-len(adj.get(n["path"], ())), n["path"]))
        for n in candidates_seed:
            if len(seeds) >= _MAX_GRAPH_CANDIDATE_SCAN:
                break
            seeds.append(n["path"])

    # 7. Deterministic BFS bounded to `clamped_depth` hops and `cap` nodes (max 40).
    discovered_dist: dict[str, int] = {}
    discovered_priority: dict[str, tuple[int, int, int, str]] = {}
    frontier: list[str] = []
    if norm_focus:
        discovered_dist[norm_focus] = 0
        discovered_priority[norm_focus] = (0, 0, 0, norm_focus)
        frontier = [norm_focus]
        for hop in range(1, clamped_depth + 1):
            next_frontier: list[str] = []
            # Process current frontier in deterministic path order.
            for cur_path in sorted(frontier):
                neighbors = sorted(
                    adj.get(cur_path, ()),
                    key=lambda item: (
                        0 if item[1]["confidence_bucket"] == "contradicts" else 1,
                        0 if item[1]["confidence_bucket"] == "explicit" else 1,
                        item[0],
                    ),
                )
                for nb_path, edge in neighbors:
                    nb_node = pages_by_path.get(nb_path)
                    if not nb_node or not _node_matches(nb_node):
                        continue
                    prio = (
                        hop,
                        0 if edge["confidence_bucket"] == "contradicts" else 1,
                        0 if edge["confidence_bucket"] == "explicit" else 1,
                        nb_path,
                    )
                    if nb_path not in discovered_dist:
                        if len(discovered_dist) >= _MAX_GRAPH_CANDIDATE_SCAN:
                            continue
                        discovered_dist[nb_path] = hop
                        discovered_priority[nb_path] = prio
                        next_frontier.append(nb_path)
                    elif prio < discovered_priority[nb_path]:
                        discovered_priority[nb_path] = prio
            frontier = next_frontier
            if not frontier:
                break
    else:
        # Project-scoped or filter-scoped view without a single focus:
        # Include deterministic seeds + 1..depth scoped neighbors up to candidate cap.
        for idx, sp in enumerate(seeds[:_MAX_GRAPH_CANDIDATE_SCAN]):
            discovered_dist[sp] = 0 if idx < 2 else 1
            has_conflict = any(e["confidence_bucket"] == "contradicts" for _, e in adj.get(sp, ()))
            discovered_priority[sp] = (
                0 if sp == project_topic_path else (1 if idx == 0 else 2),
                0 if has_conflict else 1,
                -len(adj.get(sp, ())),
                sp,
            )

    # When harness filter is active, prune non-session nodes that have no edge to a matching session
    # unless they are the explicit focus node.
    if norm_harness:
        matching_sess_paths = {
            p
            for p in discovered_dist
            if pages_by_path[p]["page_type"] == "session"
            and pages_by_path[p]["runtime"] == norm_harness
        }
        connected_to_harness = set(matching_sess_paths)
        for edge in filtered_edges:
            if edge["source_path"] in matching_sess_paths:
                connected_to_harness.add(edge["target_path"])
            if edge["target_path"] in matching_sess_paths:
                connected_to_harness.add(edge["source_path"])
        if norm_focus:
            connected_to_harness.add(norm_focus)
        discovered_dist = {p: d for p, d in discovered_dist.items() if p in connected_to_harness}
        discovered_priority = {p: pr for p, pr in discovered_priority.items() if p in connected_to_harness}

    ordered_candidates = sorted(discovered_priority.keys(), key=lambda p: discovered_priority[p])
    total_candidates = len(ordered_candidates)
    selected_paths = ordered_candidates[:cap]
    selected_set = set(selected_paths)
    truncated = total_candidates > cap
    omitted_count = max(0, total_candidates - len(selected_paths))

    selected_nodes: list[dict[str, Any]] = []
    for p in selected_paths:
        n = dict(pages_by_path[p])
        n["distance"] = discovered_dist.get(p, 0)
        n["is_focus"] = p == (norm_focus or (selected_paths[0] if selected_paths else ""))
        n["degree"] = sum(
            1
            for e in filtered_edges
            if (e["source_path"] == p and e["target_path"] in selected_set)
            or (e["target_path"] == p and e["source_path"] in selected_set)
        )
        selected_nodes.append(n)

    selected_edges = [
        e
        for e in filtered_edges
        if e["source_path"] in selected_set and e["target_path"] in selected_set
    ]
    selected_edges.sort(
        key=lambda e: (
            0 if e["confidence_bucket"] == "contradicts" else 1,
            0 if e["is_new"] else 1,
            e["source_path"],
            e["target_path"],
            e["link_type"],
        )
    )

    # 8. Build Selected-Node Evidence Panel for the focused node (or primary root).
    active_focus = norm_focus or (selected_paths[0] if selected_paths else None)
    selected_node_detail: dict[str, Any] | None = None
    if active_focus and active_focus in pages_by_path:
        fnode = pages_by_path[active_focus]
        evidence = page_evidence_data(conn, fnode)
        if allowed_page_ids is not None:
            scoped_paths = set(pages_by_path.keys()) | set(session_by_path.keys())
            evidence = {
                **evidence,
                "explicit": [
                    item
                    for item in evidence.get("explicit") or []
                    if not item.get("available")
                    or not item.get("path")
                    or str(item.get("path")) in scoped_paths
                ],
                "inferred": [
                    item
                    for item in evidence.get("inferred") or []
                    if str(item.get("path") or "") in scoped_paths
                ],
            }
        incident = [
            e
            for e in selected_edges
            if e["source_path"] == active_focus or e["target_path"] == active_focus
        ]
        selected_node_detail = {
            **fnode,
            "evidence": evidence,
            "incident_edges": incident,
        }

    return {
        "status": "ok",
        "message": "",
        "candidates": [],
        "project": project_identity,
        "focus_path": active_focus,
        "nodes": selected_nodes,
        "edges": selected_edges,
        "total_candidates": total_candidates,
        "truncated": truncated,
        "omitted_count": omitted_count,
        "selected_node": selected_node_detail,
        "filters": filters_out,
        "available_projects": available_projects,
        "available_harnesses": available_harnesses,
    }


__all__ = [
    "MAX_FOCUSED_GRAPH_NODES",
    "focused_graph_data",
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
