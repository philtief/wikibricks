"""Transactional application and conflict resolution for curation patches."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from wikibricks.curation.planning import (
    grouped,
    preflight_group,
    preview_curation_group,
    preview_group,
)
from wikibricks.curation.repository import (
    conflict_for_group,
    group_patches,
    group_receipts,
    insert_receipt,
    mark_run_applied,
    page_state,
    patches_for_run,
    receipt_count,
    target_page,
)
from wikibricks.storage.sqlite_store import SQLiteStore


def _retarget_links(
    conn: sqlite3.Connection,
    source: dict[str, Any],
    target: dict[str, Any],
) -> None:
    source_id = source["page_id"]
    target_id = target["page_id"]
    incoming = conn.execute(
        "SELECT link_id, source_page_id, link_type, origin, metadata "
        "FROM links WHERE target_page_id = ?",
        (source_id,),
    ).fetchall()
    for link_id, from_id, link_type, origin, metadata in incoming:
        if from_id != target_id:
            conn.execute(
                "INSERT INTO links "
                "(link_id, source_page_id, target_page_id, link_type, origin, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source_page_id, target_page_id, link_type) DO NOTHING",
                (
                    str(uuid4()),
                    from_id,
                    target_id,
                    link_type,
                    origin,
                    metadata,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        conn.execute("DELETE FROM links WHERE link_id = ?", (link_id,))
    outgoing = conn.execute(
        "SELECT link_id, target_page_id, link_type, origin, metadata "
        "FROM links WHERE source_page_id = ?",
        (source_id,),
    ).fetchall()
    for link_id, to_id, link_type, origin, metadata in outgoing:
        if to_id not in {source_id, target_id}:
            conn.execute(
                "INSERT INTO links "
                "(link_id, source_page_id, target_page_id, link_type, origin, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source_page_id, target_page_id, link_type) DO NOTHING",
                (
                    str(uuid4()),
                    target_id,
                    to_id,
                    link_type,
                    origin,
                    metadata,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        conn.execute("DELETE FROM links WHERE link_id = ?", (link_id,))


def _apply_patch(
    store: SQLiteStore,
    conn: sqlite3.Connection,
    patch: dict[str, Any],
    *,
    force: bool,
    created_by: str,
) -> UUID | None:
    operation = patch["operation"]
    proposal = patch["proposal"]
    patch_id = UUID(patch["patch_id"])
    if operation in {"create_page", "update_page"}:
        kwargs: dict[str, Any] = {}
        if not force:
            kwargs["expected_base_content_hash"] = (
                None
                if operation == "create_page"
                else patch["base_content_hash"]
            )
        _message, version_id = store.write_page_in_connection(
            conn,
            patch["path"],
            proposal["title"],
            proposal["content"],
            page_type=proposal["page_type"],
            created_by=created_by,
            tags=proposal["tags"],
            source_ids=proposal["source_ids"],
            parent_id=proposal["parent_id"],
            chunk_index=proposal["chunk_index"],
            content_text=proposal["content_text"],
            curation_patch_id=str(patch_id),
            **kwargs,
        )
        return UUID(version_id)
    if proposal.get("target_path") == patch["path"]:
        raise ValueError(
            f"{operation} target_path must differ from path: {patch['path']}"
        )
    source = page_state(conn, patch["path"])
    target = target_page(conn, proposal["target_path"])
    if not source or not target:
        raise RuntimeError(
            "curation cleanup precondition disappeared: "
            f"{patch['path']}"
        )
    if source["page_id"] == target["page_id"]:
        raise ValueError(
            f"{operation} target_path must differ from path: {patch['path']}"
        )
    if operation == "add_link":
        metadata = {"curation_patch_id": patch["patch_id"]}
        conn.execute(
            "INSERT INTO links "
            "(link_id, source_page_id, target_page_id, link_type, origin, metadata, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (source_page_id, target_page_id, link_type) DO NOTHING",
            (
                str(uuid4()),
                source["page_id"],
                target["page_id"],
                proposal["link_type"],
                created_by,
                json.dumps(metadata, separators=(",", ":"), sort_keys=True),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    elif operation == "retarget_links":
        _retarget_links(conn, source, target)
    elif operation == "add_alias":
        conn.execute(
            "INSERT INTO page_aliases "
            "(alias_path, target_page_id, curation_patch_id) "
            "VALUES (?, ?, ?) ON CONFLICT (alias_path) DO NOTHING",
            (patch["path"], target["page_id"], str(patch_id)),
        )
        conn.execute(
            "UPDATE page_aliases SET target_page_id = ? "
            "WHERE target_page_id = ?",
            (target["page_id"], source["page_id"]),
        )
    elif operation == "supersede_page":
        conn.execute(
            "UPDATE pages SET status = 'superseded', "
            "superseded_by_page_id = ?, updated_at = ? WHERE page_id = ?",
            (
                target["page_id"],
                datetime.now(timezone.utc).isoformat(),
                source["page_id"],
            ),
        )
        conn.execute(
            "UPDATE page_aliases SET target_page_id = ? "
            "WHERE target_page_id = ?",
            (target["page_id"], source["page_id"]),
        )
    conn.execute(
        "INSERT INTO operations "
        "(operation_id, op_type, path, details, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            str(uuid4()),
            operation,
            patch["path"],
            json.dumps({"curation_patch_id": patch["patch_id"]}),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return None


def _apply_group(
    store: SQLiteStore,
    conn: sqlite3.Connection,
    run_id: UUID,
    group_id: UUID,
    patches: list[dict[str, Any]],
    *,
    force: bool,
    failpoint: Callable[[str], None],
    created_by: str = "remote-curator",
) -> tuple[str, list[dict[str, Any]]]:
    processed = receipt_count(conn, patches)
    if processed == len(patches):
        return "already_processed", []
    if processed:
        raise RuntimeError(
            f"curation group has partial receipts: {group_id}"
        )
    statuses, conflicts = preflight_group(
        conn,
        patches,
        force=force,
    )
    if conflicts:
        conn.execute(
            "INSERT INTO curation_conflicts "
            "(conflict_id, run_id, group_id, details) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (run_id, group_id) DO UPDATE "
            "SET details = excluded.details WHERE curation_conflicts.status = 'pending'",
            (
                str(uuid4()),
                str(run_id),
                str(group_id),
                json.dumps(conflicts, separators=(",", ":"), sort_keys=True),
            ),
        )
        return "conflict", conflicts
    for patch, patch_status in zip(patches, statuses):
        if patch_status == "already_applied":
            state = page_state(conn, patch["path"])
            result_id = UUID(state["version_id"]) if state else None
            insert_receipt(
                conn,
                run_id,
                patch,
                status="already_applied",
                result_version_id=result_id,
            )
        else:
            result_id = _apply_patch(
                store,
                conn,
                patch,
                force=force,
                created_by=created_by,
            )
            insert_receipt(
                conn,
                run_id,
                patch,
                status="applied",
                result_version_id=result_id,
            )
    failpoint("before_group_commit")
    return "applied", []


def apply_run(
    store: SQLiteStore,
    run_id: UUID,
    *,
    policy: str = "safe",
    failpoint: Callable[[str], None] | None = None,
    created_by: str = "remote-curator",
) -> dict[str, Any]:
    if policy not in {"safe", "all"}:
        raise ValueError("curation policy must be 'safe' or 'all'")
    store.migrate()
    trigger = failpoint or (lambda _stage: None)
    with store.connection() as conn:
        patches = patches_for_run(conn, run_id)
    results = []
    for group_id, items in grouped(patches):
        needs_review = policy == "safe" and any(
            item["risk_class"] != "low" for item in items
        )
        with store.connection(write=True) as conn:
            # A stale group can no longer be approved, so only a current one waits for review.
            if (
                needs_review
                and not receipt_count(conn, items)
                and not preflight_group(conn, items)[1]
            ):
                status, details = "review_required", []
            else:
                status, details = _apply_group(
                    store,
                    conn,
                    run_id,
                    group_id,
                    items,
                    force=False,
                    failpoint=trigger,
                    created_by=created_by,
                )
                mark_run_applied(conn, run_id)
        results.append(
            {
                "group_id": str(group_id),
                "status": status,
                "details": details,
            }
        )
    return {
        "run_id": str(run_id),
        "groups": results,
        "counts": dict(Counter(item["status"] for item in results)),
    }


def resolve_conflict(
    store: SQLiteStore,
    run_id: UUID,
    group_id: UUID,
    *,
    action: str,
) -> dict[str, Any]:
    if action == "defer":
        return {
            "run_id": str(run_id),
            "group_id": str(group_id),
            "resolution": "deferred",
        }
    if action not in {"keep_local", "accept_remote", "merged"}:
        raise ValueError(
            "resolution must be keep_local, accept_remote, merged, or defer"
    )
    store.migrate()
    with store.connection(write=True) as conn:
        conflict = conn.execute(
            "SELECT conflict_id FROM curation_conflicts "
            "WHERE run_id = ? AND group_id = ? AND status = 'pending'",
            (
                str(run_id),
                str(group_id),
            ),
        ).fetchone()
        if not conflict:
            raise KeyError(
                "pending curation conflict not found: "
                f"{run_id}/{group_id}"
            )
        patches = [
            patch
            for patch in patches_for_run(conn, run_id)
            if UUID(patch["group_id"]) == group_id
        ]
        if action == "accept_remote":
            status, details = _apply_group(
                store,
                conn,
                run_id,
                group_id,
                patches,
                force=True,
                failpoint=lambda _stage: None,
            )
            if status == "conflict":
                raise RuntimeError(
                    "remote proposal no longer has a valid target: "
                    f"{details}"
                )
        else:
            receipt_status = (
                "kept_local" if action == "keep_local" else "merged"
            )
            for patch in patches:
                state = page_state(conn, patch["path"])
                result_id = UUID(state["version_id"]) if state else None
                insert_receipt(
                    conn,
                    run_id,
                    patch,
                    status=receipt_status,
                    result_version_id=result_id,
                )
        conn.execute(
            "UPDATE curation_conflicts SET status = 'resolved', "
            "resolution = ?, resolved_at = ? WHERE conflict_id = ?",
            (action, datetime.now(timezone.utc).isoformat(), conflict[0]),
        )
        mark_run_applied(conn, run_id)
    return {
        "run_id": str(run_id),
        "group_id": str(group_id),
        "resolution": action,
    }


class ReviewPreviewError(RuntimeError):
    """Raised when a single-group review decision cannot proceed safely."""

    def __init__(self, code: str, message: str, *, current_preview_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.current_preview_id = current_preview_id


def review_group(
    store: SQLiteStore,
    run_id: UUID,
    group_id: UUID,
    *,
    action: str | None = None,
    preview_id: str | None = None,
    failpoint: Callable[[str], None] | None = None,
    created_by: str = "reviewed-curator",
) -> dict[str, Any]:
    """Preview or execute a guarded single-group curation decision (R09).

    - `action=None`: strictly read-only preview (no DB writes or migrations).
    - `action='defer'`: verifies `preview_id` and makes zero DB writes.
    - `action='approve'`: rechecks `preview_id` and preflight inside the write
      transaction and reuses `_apply_group(force=False)` for ONLY this group.
    - `action='keep-local'`: rechecks `preview_id` inside the write transaction
      and records `kept_local` receipts for ONLY this group.
    """
    if action is None:
        return preview_group(store, run_id, group_id)

    if action not in {"approve", "keep-local", "defer"}:
        raise ValueError("review action must be approve, keep-local, or defer")
    clean_preview_id = str(preview_id or "").strip()
    if not clean_preview_id:
        raise ReviewPreviewError(
            "missing_preview_id",
            "--preview-id is required for approve, keep-local, or defer",
        )

    if action == "defer":
        current = preview_group(store, run_id, group_id)
        if clean_preview_id != current["preview_id"]:
            raise ReviewPreviewError(
                "preview_changed",
                "preview_id does not match the current group state; re-run preview first",
                current_preview_id=current["preview_id"],
            )
        return {
            "run_id": str(run_id),
            "group_id": str(group_id),
            "action": "defer",
            "status": "deferred",
            "preview_id": clean_preview_id,
            "replayed": False,
        }

    trigger = failpoint or (lambda _stage: None)
    with store.connection(write=True) as conn:
        patches = group_patches(conn, run_id, group_id)
        receipts = group_receipts(conn, patches)
        processed = len(receipts)
        if processed == len(patches):
            statuses = {rec["status"] for rec in receipts.values()}
            if action == "approve" and statuses <= {"applied", "already_applied"}:
                return {
                    "run_id": str(run_id),
                    "group_id": str(group_id),
                    "action": action,
                    "status": "already_processed",
                    "preview_id": clean_preview_id,
                    "replayed": True,
                }
            if action == "keep-local" and statuses == {"kept_local"}:
                return {
                    "run_id": str(run_id),
                    "group_id": str(group_id),
                    "action": action,
                    "status": "already_processed",
                    "preview_id": clean_preview_id,
                    "replayed": True,
                }
            raise ReviewPreviewError(
                "already_decided",
                f"group already has terminal receipts ({', '.join(sorted(statuses))})",
            )
        if processed > 0:
            raise ReviewPreviewError(
                "partial_receipts",
                f"curation group has partial receipts: {group_id}",
            )

        conflict_rec = conflict_for_group(conn, run_id, group_id)
        if conflict_rec and conflict_rec["status"] == "resolved":
            raise ReviewPreviewError(
                "already_resolved",
                f"curation conflict is already resolved ({conflict_rec['resolution']}): {run_id}/{group_id}",
            )

        current = preview_curation_group(conn, run_id, group_id)
        if clean_preview_id != current["preview_id"]:
            raise ReviewPreviewError(
                "preview_changed",
                "local page state changed after preview (or preview_id is mismatched); re-run preview",
                current_preview_id=current["preview_id"],
            )

        if action == "approve":
            if conflict_rec and conflict_rec["status"] == "pending":
                raise ReviewPreviewError(
                    "conflict_requires_resolve",
                    "group has a pending conflict; resolve with wikibricks sync resolve or keep-local",
                    current_preview_id=current["preview_id"],
                )
            status, details = _apply_group(
                store,
                conn,
                run_id,
                group_id,
                patches,
                force=False,
                failpoint=trigger,
                created_by=created_by,
            )
            if status == "conflict":
                reasons = "; ".join(str(item.get("reason") or "conflict") for item in details)
                raise ReviewPreviewError(
                    "conflict",
                    f"group cannot be approved safely: {reasons}",
                    current_preview_id=current["preview_id"],
                )
            mark_run_applied(conn, run_id)
            return {
                "run_id": str(run_id),
                "group_id": str(group_id),
                "action": "approve",
                "status": status,
                "preview_id": clean_preview_id,
                "replayed": False,
            }

        # action == "keep-local": record kept_local receipts for ONLY this group.
        for patch in patches:
            state = page_state(conn, patch["path"])
            result_id = UUID(state["version_id"]) if state else None
            insert_receipt(
                conn,
                run_id,
                patch,
                status="kept_local",
                result_version_id=result_id,
            )
        if conflict_rec and conflict_rec["status"] == "pending":
            conn.execute(
                "UPDATE curation_conflicts SET status = 'resolved', "
                "resolution = 'keep_local', resolved_at = ? WHERE conflict_id = ?",
                (datetime.now(timezone.utc).isoformat(), conflict_rec["conflict_id"]),
            )
        trigger("before_group_commit")
        mark_run_applied(conn, run_id)
        return {
            "run_id": str(run_id),
            "group_id": str(group_id),
            "action": "keep-local",
            "status": "kept_local",
            "preview_id": clean_preview_id,
            "replayed": False,
        }
