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


def list_projects_summary(conn: sqlite3.Connection, *, catalog: Any = None) -> dict[str, Any]:
    """Return resolved projects with bounded counts and latest handoff metadata plus unfiled sessions."""
    catalog = catalog or build_project_catalog(conn)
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

    return {
        "status": "ok",
        "project_key": resolved_key,
        "resolution": resolution.to_dict(),
        "briefing": briefing,
        "pages": scoped_pages,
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


__all__ = [
    "list_projects_summary",
    "normalize_utc_iso",
    "page_evidence_data",
    "parse_date_bound",
    "pending_review_summary",
    "project_detail_data",
]
