"""Preflight planning and read-only single-group previews for local curation patch groups."""

from __future__ import annotations

import difflib
import sqlite3
from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from wikibricks.curation.protocol import content_hash
from wikibricks.curation.repository import (
    conflict_for_group,
    group_patches,
    group_receipts,
    page_state,
    patches_for_run,
    receipt_count,
    run_metadata,
    target_page,
)
from wikibricks.storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from psycopg import Connection

    from wikibricks.postgres_store import PostgresStore


def grouped(
    patches: Iterable[dict[str, Any]],
) -> list[tuple[UUID, list[dict[str, Any]]]]:
    groups: dict[UUID, list[dict[str, Any]]] = {}
    for patch in patches:
        groups.setdefault(UUID(patch["group_id"]), []).append(patch)
    return [
        (
            group_id,
            sorted(items, key=lambda item: item["position"]),
        )
        for group_id, items in groups.items()
    ]


def _conflict_detail(
    patch: dict[str, Any],
    local: dict[str, Any] | None,
    reason: str,
) -> dict[str, Any]:
    return {
        "patch_id": patch["patch_id"],
        "operation": patch["operation"],
        "path": patch["path"],
        "base_version_id": patch["base_version_id"],
        "base_content_hash": patch["base_content_hash"],
        "local": local,
        "remote": patch["proposal"],
        "reason": reason,
    }


def _link_exists(
    conn: Connection,
    source: dict[str, Any],
    target: dict[str, Any],
    link_type: str,
) -> bool:
    placeholder = "?" if isinstance(conn, sqlite3.Connection) else "%s"
    row = conn.execute(
        "SELECT 1 FROM links WHERE source_page_id = "
        f"{placeholder} AND target_page_id = {placeholder} "
        f"AND link_type = {placeholder}",
        (source["page_id"], target["page_id"], link_type),
    ).fetchone()
    return row is not None


def preflight_group(
    conn: Connection,
    patches: list[dict[str, Any]],
    *,
    lock: bool,
    force: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    statuses = []
    conflicts = []
    supersedes = {
        patch["path"]: patch["proposal"]["target_path"]
        for patch in patches
        if patch["operation"] == "supersede_page"
    }
    created_in_group: set[str] = set()
    for patch in patches:
        operation = patch["operation"]
        local = page_state(conn, patch["path"], lock=lock)
        if operation == "create_page":
            if local is None:
                statuses.append("applicable")
                created_in_group.add(patch["path"])
            elif (
                local["status"] == "active"
                and local["content_hash"] == patch["proposed_hash"]
            ):
                statuses.append("already_applied")
                created_in_group.add(patch["path"])
            elif force and local["status"] == "active":
                statuses.append("applicable")
                created_in_group.add(patch["path"])
            else:
                statuses.append("conflict")
                conflicts.append(
                    _conflict_detail(patch, local, "path already exists")
                )
            continue
        target_path = patch["proposal"].get("target_path")
        target = (
            target_page(conn, target_path, lock=lock)
            if target_path
            else None
        )
        target_available = bool(target) or (
            target_path is not None and target_path in created_in_group
        )
        if (
            operation == "supersede_page"
            and local
            and local["status"] == "superseded"
        ):
            if (
                target
                and local["superseded_by_page_id"] == target["page_id"]
            ):
                statuses.append("already_applied")
            else:
                statuses.append("conflict")
                conflicts.append(
                    _conflict_detail(
                        patch,
                        local,
                        "page is already superseded elsewhere",
                    )
                )
            continue
        if operation == "add_alias":
            placeholder = "?" if isinstance(conn, sqlite3.Connection) else "%s"
            alias = conn.execute(
                f"SELECT target_page_id FROM page_aliases WHERE alias_path = {placeholder}",
                (patch["path"],),
            ).fetchone()
            if alias and target and str(alias[0]) == target["page_id"]:
                statuses.append("already_applied")
                continue
            if alias:
                statuses.append("conflict")
                conflicts.append(
                    _conflict_detail(
                        patch,
                        local,
                        "alias points to another page",
                    )
                )
                continue
        if local is None:
            statuses.append("conflict")
            conflicts.append(
                _conflict_detail(patch, None, "base page is missing")
            )
            continue
        if (
            operation == "add_link"
            and target
            and _link_exists(conn, local, target, patch["proposal"]["link_type"])
        ):
            statuses.append("already_applied")
            continue
        base_matches = (
            local["version_id"] == patch["base_version_id"]
            and local["content_hash"] == patch["base_content_hash"]
        )
        if operation == "update_page" and local["status"] != "active":
            statuses.append("conflict")
            conflicts.append(
                _conflict_detail(patch, local, "target page is not active")
            )
        elif (
            operation == "update_page"
            and local["content_hash"] == patch["proposed_hash"]
        ):
            statuses.append("already_applied")
        elif not force and (
            local["status"] != "active" or not base_matches
        ):
            statuses.append("conflict")
            conflicts.append(
                _conflict_detail(
                    patch,
                    local,
                    "local page changed after the remote base",
                )
            )
        elif (
            operation
            in {"add_link", "retarget_links", "add_alias", "supersede_page"}
            and not target_available
        ):
            statuses.append("conflict")
            conflicts.append(
                _conflict_detail(
                    patch,
                    local,
                    "canonical target is missing or inactive",
                )
            )
        elif (
            operation == "add_alias"
            and local["status"] == "active"
            and supersedes.get(patch["path"]) != target_path
        ):
            statuses.append("conflict")
            conflicts.append(
                _conflict_detail(
                    patch,
                    local,
                    "active page is not superseded in this group",
                )
            )
        else:
            statuses.append("applicable")
    return statuses, conflicts


def plan_run(
    store: PostgresStore | SQLiteStore,
    run_id: UUID,
    *,
    policy: str = "safe",
) -> dict[str, Any]:
    if policy not in {"safe", "all"}:
        raise ValueError("curation policy must be 'safe' or 'all'")
    store.migrate()
    groups = []
    with store.connection() as conn:
        patches = patches_for_run(conn, run_id)
        for group_id, items in grouped(patches):
            processed = receipt_count(conn, items)
            if processed == len(items):
                status = "already_processed"
                details = []
            elif processed:
                status = "conflict"
                details = [{"reason": "patch group has partial receipts"}]
            elif policy == "safe" and any(
                item["risk_class"] != "low" for item in items
            ):
                status = "review_required"
                details = []
            else:
                patch_statuses, details = preflight_group(
                    conn,
                    items,
                    lock=False,
                )
                if details:
                    status = "conflict"
                elif all(
                    value == "already_applied"
                    for value in patch_statuses
                ):
                    status = "already_applied"
                else:
                    status = "applicable"
            groups.append(
                {
                    "group_id": str(group_id),
                    "status": status,
                    "details": details,
                }
            )
    return {
        "run_id": str(run_id),
        "groups": groups,
        "counts": dict(Counter(item["status"] for item in groups)),
    }


_RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
_MAX_DIFF_LINES = 80
_MAX_DIFF_CHARS = 6000


def _render_page_snapshot(
    title: str | None,
    content: dict[str, Any] | None,
    tags: list[str] | None,
) -> str:
    if title is None and not content:
        return ""
    body = str((content or {}).get("body") or "")
    summary = str((content or {}).get("summary") or "")
    tag_line = ", ".join(str(t) for t in (tags or []))
    parts = [f"Title: {title or ''}"]
    if tag_line:
        parts.append(f"Tags: {tag_line}")
    if summary:
        parts.append(f"Summary: {summary}")
    if body:
        parts.append("")
        parts.append(body)
    return "\n".join(parts)


def _bounded_unified_diff(
    before_text: str,
    after_text: str,
    *,
    path: str,
    max_lines: int = _MAX_DIFF_LINES,
    max_chars: int = _MAX_DIFF_CHARS,
) -> dict[str, Any]:
    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile=f"local:{path}",
            tofile=f"proposed:{path}",
            lineterm="",
            n=2,
        )
    )
    truncated = False
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines]
        truncated = True
    joined = "\n".join(diff_lines)
    if len(joined) > max_chars:
        joined = joined[:max_chars]
        truncated = True
    return {
        "text": joined,
        "line_count": len(diff_lines),
        "truncated": truncated,
    }


def _affected_paths(patches: list[dict[str, Any]]) -> list[str]:
    paths: set[str] = set()
    for patch in patches:
        paths.add(str(patch["path"]))
        target_path = patch["proposal"].get("target_path")
        if target_path:
            paths.add(str(target_path))
    return sorted(paths)


def _current_affected_states(
    conn: Connection,
    patches: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any] | None], list[dict[str, Any]]]:
    """Read current local state for every path touched by the group."""
    states_by_path: dict[str, dict[str, Any] | None] = {}
    fingerprints: list[dict[str, Any]] = []
    placeholder = "?" if isinstance(conn, sqlite3.Connection) else "%s"
    for path in _affected_paths(patches):
        state = page_state(conn, path, lock=False)
        states_by_path[path] = state
        alias_row = conn.execute(
            f"SELECT target_page_id FROM page_aliases WHERE alias_path = {placeholder}",
            (path,),
        ).fetchone()
        fingerprints.append(
            {
                "path": path,
                "exists": state is not None,
                "status": state["status"] if state else None,
                "version_id": state["version_id"] if state else None,
                "version": state["version"] if state else None,
                "content_hash": state["content_hash"] if state else None,
                "superseded_by_page_id": state["superseded_by_page_id"] if state else None,
                "alias_target_page_id": str(alias_row[0]) if alias_row else None,
            }
        )
    return states_by_path, fingerprints


def compute_group_preview_id(
    *,
    manifest_hash: str,
    run_id: UUID | str,
    group_id: UUID | str,
    patches: list[dict[str, Any]],
    affected_fingerprints: list[dict[str, Any]],
) -> str:
    """Deterministic preview identifier covering manifest, patches, base hashes, and current states."""
    payload = {
        "schema": 1,
        "manifest_hash": str(manifest_hash),
        "run_id": str(run_id),
        "group_id": str(group_id),
        "patches": [
            {
                "patch_id": patch["patch_id"],
                "position": patch["position"],
                "operation": patch["operation"],
                "path": patch["path"],
                "base_version_id": patch["base_version_id"],
                "base_content_hash": patch["base_content_hash"],
                "proposed_hash": patch["proposed_hash"],
            }
            for patch in patches
        ],
        "affected_states": affected_fingerprints,
    }
    return content_hash(payload)[:24]


def _patch_preview_entry(
    patch: dict[str, Any],
    local: dict[str, Any] | None,
    patch_status: str,
) -> dict[str, Any]:
    op = str(patch["operation"])
    proposal = patch["proposal"]
    base_version = local["version"] if local else None
    entry: dict[str, Any] = {
        "patch_id": patch["patch_id"],
        "position": patch["position"],
        "operation": op,
        "path": patch["path"],
        "risk_class": patch["risk_class"],
        "reason": patch["reason"],
        "evidence_ids": list(patch["evidence_ids"]),
        "base_version": base_version,
        "base_version_id": patch["base_version_id"],
        "base_content_hash": patch["base_content_hash"],
        "proposed_hash": patch["proposed_hash"],
        "local_version_id": local["version_id"] if local else None,
        "local_content_hash": local["content_hash"] if local else None,
        "preflight_status": patch_status,
        "diff": None,
        "structural_change": None,
    }
    if op in {"create_page", "update_page"}:
        before_text = (
            _render_page_snapshot(local["title"], local["content"], local["tags"])
            if local
            else ""
        )
        after_text = _render_page_snapshot(
            proposal.get("title"),
            proposal.get("content"),
            proposal.get("tags"),
        )
        entry["diff"] = _bounded_unified_diff(before_text, after_text, path=patch["path"])
    else:
        target_path = str(proposal.get("target_path") or "")
        link_type = proposal.get("link_type")
        if op == "add_link":
            summary = f"Add link [{link_type}]: {patch['path']} -> {target_path}"
        elif op == "add_alias":
            summary = f"Add alias: {patch['path']} -> {target_path}"
        elif op == "retarget_links":
            summary = f"Retarget links: {patch['path']} -> {target_path}"
        elif op == "supersede_page":
            summary = f"Supersede page: {patch['path']} -> {target_path}"
        else:
            summary = f"{op}: {patch['path']} -> {target_path}"
        entry["structural_change"] = {
            "operation": op,
            "source_path": patch["path"],
            "target_path": target_path,
            "link_type": link_type,
            "summary": summary,
        }
    return entry


def preview_curation_group(
    conn: Connection,
    run_id: UUID,
    group_id: UUID,
) -> dict[str, Any]:
    """Build a strictly read-only, deterministic preview for one (run_id, group_id) group (R09)."""
    run_meta = run_metadata(conn, run_id)
    patches = group_patches(conn, run_id, group_id)
    receipts = group_receipts(conn, patches)
    conflict_rec = conflict_for_group(conn, run_id, group_id)
    states_by_path, fingerprints = _current_affected_states(conn, patches)
    preview_id = compute_group_preview_id(
        manifest_hash=run_meta["manifest_hash"],
        run_id=run_id,
        group_id=group_id,
        patches=patches,
        affected_fingerprints=fingerprints,
    )

    patch_statuses, preflight_conflicts = preflight_group(
        conn,
        patches,
        lock=False,
        force=False,
    )

    processed = len(receipts)
    if processed == len(patches):
        state = "already_processed"
    elif processed > 0:
        state = "partial_receipts"
    elif conflict_rec and conflict_rec["status"] == "resolved":
        state = "conflict_resolved"
    elif conflict_rec and conflict_rec["status"] == "pending":
        state = "conflict"
    elif preflight_conflicts:
        state = "stale"
    elif all(status == "already_applied" for status in patch_statuses):
        state = "already_applied"
    else:
        state = "review_ready"

    is_stale_or_conflicting = state in {"stale", "conflict", "partial_receipts"}
    highest_risk = max(
        (str(p["risk_class"]) for p in patches),
        key=lambda r: _RISK_ORDER.get(r, 0),
    )
    operations = list(dict.fromkeys(str(p["operation"]) for p in patches))
    reasons = list(dict.fromkeys(str(p["reason"]) for p in patches if p.get("reason")))
    evidence_ids = list(
        dict.fromkeys(
            str(eid) for p in patches for eid in (p.get("evidence_ids") or []) if str(eid)
        )
    )
    patch_previews = [
        _patch_preview_entry(patch, states_by_path.get(patch["path"]), p_status)
        for patch, p_status in zip(patches, patch_statuses)
    ]
    conflict_reasons = list(
        dict.fromkeys(
            [str(c["reason"]) for c in preflight_conflicts if c.get("reason")]
            + (
                [
                    str(c["reason"])
                    for c in (conflict_rec.get("details") or [])
                    if isinstance(c, dict) and c.get("reason")
                ]
                if conflict_rec
                else []
            )
            + (["patch group has partial receipts"] if state == "partial_receipts" else [])
        )
    )

    run_s = str(run_id)
    grp_s = str(group_id)
    cli_commands: dict[str, str] = {
        "preview": f"wikibricks sync review {run_s} {grp_s}",
    }
    if state in {"review_ready", "already_applied"}:
        cli_commands["approve"] = (
            f"wikibricks sync review {run_s} {grp_s} "
            f"--action approve --preview-id {preview_id}"
        )
    if state in {"review_ready", "already_applied", "stale", "conflict"}:
        cli_commands["keep_local"] = (
            f"wikibricks sync review {run_s} {grp_s} "
            f"--action keep-local --preview-id {preview_id}"
        )
        cli_commands["defer"] = (
            f"wikibricks sync review {run_s} {grp_s} "
            f"--action defer --preview-id {preview_id}"
        )
    if conflict_rec and conflict_rec["status"] == "pending":
        cli_commands["resolve_keep_local"] = (
            f"wikibricks sync resolve {run_s} {grp_s} --action keep_local"
        )

    return {
        "run_id": run_s,
        "group_id": grp_s,
        "manifest_hash": run_meta["manifest_hash"],
        "published_at": run_meta["published_at"],
        "preview_id": preview_id,
        "state": state,
        "is_stale_or_conflicting": is_stale_or_conflicting,
        "can_approve": state in {"review_ready", "already_applied"},
        "risk_class": highest_risk,
        "operations": operations,
        "affected_paths": _affected_paths(patches),
        "reasons": reasons,
        "evidence_ids": evidence_ids,
        "patch_count": len(patches),
        "receipt_count": processed,
        "receipt_statuses": sorted({r["status"] for r in receipts.values()}),
        "patches": patch_previews,
        "conflicts": preflight_conflicts,
        "conflict_reasons": conflict_reasons,
        "conflict_record": conflict_rec,
        "cli_commands": cli_commands,
    }


def preview_group(
    store: PostgresStore | SQLiteStore,
    run_id: UUID,
    group_id: UUID,
) -> dict[str, Any]:
    """Read-only preview wrapper that never migrates or writes to the database."""
    with store.connection() as conn:
        return preview_curation_group(conn, run_id, group_id)


def list_pending_group_previews(conn: Connection) -> dict[str, Any]:
    """Return all pending (run_id, group_id) previews split into ready vs stale/conflicting."""
    if isinstance(conn, sqlite3.Connection):
        has_tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('curation_runs', 'curation_patches', 'curation_receipts', 'curation_conflicts')"
        ).fetchone()
        if not has_tables or int(has_tables[0]) < 4:
            return {"ready": [], "stale_or_conflicting": [], "total_pending": 0}
    rows = conn.execute(
        "SELECT DISTINCT p.run_id, p.group_id, r.published_at "
        "FROM curation_patches p "
        "JOIN curation_runs r ON r.run_id = p.run_id "
        "LEFT JOIN curation_receipts rc ON rc.patch_id = p.patch_id "
        "WHERE rc.patch_id IS NULL "
        "ORDER BY r.published_at DESC, p.run_id ASC, p.group_id ASC"
    ).fetchall()
    ready: list[dict[str, Any]] = []
    stale_or_conflicting: list[dict[str, Any]] = []
    for run_raw, grp_raw, _pub in rows:
        preview = preview_curation_group(conn, UUID(str(run_raw)), UUID(str(grp_raw)))
        if preview["state"] in {"already_processed", "conflict_resolved"}:
            continue
        if preview["is_stale_or_conflicting"]:
            stale_or_conflicting.append(preview)
        else:
            ready.append(preview)
    return {
        "ready": ready,
        "stale_or_conflicting": stale_or_conflicting,
        "total_pending": len(ready) + len(stale_or_conflicting),
    }


def render_group_preview_text(preview: dict[str, Any]) -> str:
    """Format a human-readable CLI preview for one curation patch group."""
    lines = [
        f"Run:        {preview['run_id']}",
        f"Group:      {preview['group_id']}",
        f"Preview ID: {preview['preview_id']}",
        f"State:      {preview['state']} (risk: {preview['risk_class']})",
        f"Operations: {', '.join(preview['operations'])}",
        f"Paths:      {', '.join(preview['affected_paths'])}",
    ]
    if preview["reasons"]:
        lines.append(f"Reason:     {'; '.join(preview['reasons'])}")
    if preview["evidence_ids"]:
        lines.append(f"Evidence:   {', '.join(preview['evidence_ids'])}")
    if preview["conflict_reasons"]:
        lines.append(f"Conflicts:  {'; '.join(preview['conflict_reasons'])}")
    for patch in preview["patches"]:
        lines.append("")
        base_str = f"v{patch['base_version']}" if patch["base_version"] is not None else "new page"
        lines.append(
            f"--- [{patch['position']}] {patch['operation']} {patch['path']} "
            f"({base_str}, preflight={patch['preflight_status']}) ---"
        )
        if patch["structural_change"]:
            lines.append(f"Structural change: {patch['structural_change']['summary']}")
        if patch["diff"] and patch["diff"]["text"]:
            lines.append(patch["diff"]["text"])
            if patch["diff"]["truncated"]:
                lines.append("... (diff truncated)")
    lines.append("")
    lines.append("Next step commands (single group only):")
    for label, cmd in preview["cli_commands"].items():
        lines.append(f"  {label}: {cmd}")
    return "\n".join(lines)
