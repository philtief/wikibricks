"""Merge suggestions that no longer fit the current page into it, instead of losing them."""

from __future__ import annotations

import difflib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from typing import Any
from uuid import uuid5

from wikibricks.curation import apply_run, build_manifest, get_or_create_replica_id, store_manifest
from wikibricks.curation.digest import SUMMARY_MAX_CHARS
from wikibricks.curation.protocol import content_hash
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks_curator.digest import Chat, _resource, _shorten
from wikibricks_curator.evidence import _active_pages
from wikibricks_remote.proposals import build_patches
from wikibricks_remote.resources import load_policy

_MAX_CHANGE_CHARS = 30000


def _rejected(conn: Any, since: str) -> list[dict[str, Any]]:
    """Return page suggestions that were set aside as conflicts, not ones a person declined."""
    rows = conn.execute(
        "SELECT p.patch_id, p.path, p.risk_class, p.reason, p.proposal, r.published_at, x.applied_at, "
        "coalesce(base.content, (SELECT json_extract(earlier.proposal, '$.content') "
        "FROM curation_patches earlier WHERE earlier.patch_id = p.base_version_id)) AS base "
        "FROM curation_receipts x JOIN curation_patches p USING (patch_id) "
        "JOIN curation_runs r ON r.run_id = p.run_id "
        "JOIN curation_conflicts c ON c.run_id = p.run_id AND c.group_id = p.group_id "
        "AND c.resolution = 'keep_local' "
        "JOIN pages ON pages.path = p.path AND pages.status = 'active' "
        "LEFT JOIN page_versions base ON base.version_id = p.base_version_id "
        "WHERE x.status = 'kept_local' AND x.applied_at >= ? "
        "AND p.operation IN ('create_page', 'update_page') "
        # The rest of a duplicate cleanup was rejected too, so its page text alone makes no sense.
        "AND NOT EXISTS (SELECT 1 FROM curation_patches other WHERE other.run_id = p.run_id "
        "AND other.group_id = p.group_id AND other.operation = 'supersede_page') "
        "ORDER BY p.path, r.input_watermark, r.published_at, p.position",
        (since,),
    ).fetchall()
    return [dict(row) for row in rows]


def _changes(item: dict[str, Any]) -> str:
    proposed = json.loads(item["proposal"])["content"]
    if not item["base"]:
        return str(proposed.get("body") or "")
    before = str(json.loads(item["base"]).get("body") or "").splitlines()
    after = str(proposed.get("body") or "").splitlines()
    return "\n".join(list(difflib.unified_diff(before, after, lineterm="", n=1))[2:])


def _batches(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split by risk, so a risky suggestion waits for review alone, and by size."""
    result: list[list[dict[str, Any]]] = []
    for _low, same_risk in groupby(
        sorted(items, key=lambda item: item["risk_class"] != "low"), key=lambda item: item["risk_class"] == "low"
    ):
        size = _MAX_CHANGE_CHARS + 1
        for item in same_risk:
            size += len(item["changes"])
            if size > _MAX_CHANGE_CHARS:
                result.append([])
                size = len(item["changes"])
            result[-1].append(item)
    return result


def _edited(body: str, reply: Any) -> tuple[str, list[str]]:
    """Apply the edits; everything they do not name stays exactly as it is."""
    if not isinstance(reply, dict) or not isinstance(reply.get("edits"), list):
        return body, ["the reply needs an edits list"]
    if not isinstance(reply.get("summary"), str) or not reply["summary"].strip():
        return body, ["summary is missing"]
    problems = []
    for number, edit in enumerate(reply["edits"], start=1):
        if not isinstance(edit, dict) or not all(isinstance(edit.get(key), str) for key in ("old", "new")):
            problems.append(f"edit {number} needs the strings old and new")
        elif not edit["old"].strip():
            body = f"{body.rstrip()}\n\n{edit['new'].strip()}"
        elif (count := body.count(edit["old"])) != 1:
            problems.append(f"edit {number}: old appears {count} times in body; copy one exact, unique passage")
        else:
            body = body.replace(edit["old"], edit["new"])
    return body, problems


def _ask(chat: Chat, page: dict[str, Any], items: list[dict[str, Any]]) -> tuple[str, str]:
    """Return the merged summary and body; raise when the model fails twice."""
    body = str(page["content"].get("body") or "")
    request = {
        "path": page["path"],
        "title": page["title"],
        "updated_at": page["updated_at"],
        "summary": str(page["content"].get("summary") or ""),
        "body": body,
        "suggestions": [
            {"suggested_at": item["published_at"], "reason": item["reason"], "changes": item["changes"]}
            for item in items
        ],
    }
    prompt, schema = _resource("merge.md"), json.loads(_resource("merge.schema.json"))
    attempt, error = request, ""
    for _attempt in (1, 2):
        try:
            reply = chat(prompt, attempt, schema)
        except Exception as exc:
            error = str(exc)[:300]
            continue
        merged, problems = _edited(body, reply)
        if not problems:
            return _shorten(reply["summary"], SUMMARY_MAX_CHARS), merged
        error = "; ".join(problems)
        attempt = {**request, "rejected_reply": reply, "problems": problems}
    raise RuntimeError(error)


def run_merge(
    database_path: str | Path,
    *,
    chat: Chat,
    limit: int = 25,
    since_days: int = 7,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Merge set-aside suggestions into up to `limit` pages, one model call per batch."""
    store = SQLiteStore(database_path)
    store.migrate()
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
    with store.connection() as conn:
        rejected = _rejected(conn, since)
    pending: dict[str, list[dict[str, Any]]] = {}
    for item in rejected:
        # Per page, because a page the model fails on must not hold back or skip the others.
        done = store.get_sync_cursor(f"curator:merge:{item['path']}").get("merged_through", "")
        if item["applied_at"] > done:
            pending.setdefault(item["path"], []).append({**item, "changes": _changes(item)})
    replica_id = get_or_create_replica_id(store)
    results = []
    for path, items in list(pending.items())[:limit]:
        result: dict[str, Any] = {"path": path, "suggestions": len(items), "status": "nothing_new", "run_ids": []}
        results.append(result)
        try:
            for batch in _batches(items):
                status, run_id, diff = _merge_batch(store, replica_id, path, batch, chat=chat, dry_run=dry_run)
                if run_id:
                    result["status"] = status
                    result["run_ids"].append(run_id)
                    result.setdefault("diff", []).extend(diff)
        except Exception as exc:
            result.update(status="error", error=str(exc)[:300])
            continue
        if not dry_run:
            store.set_sync_cursor(
                f"curator:merge:{path}", {"merged_through": max(item["applied_at"] for item in items)}
            )
    return {
        "pages": results,
        "errors": sum(result["status"] == "error" for result in results),
        "waiting": max(0, len(pending) - limit),
    }


def _merge_batch(
    store: SQLiteStore,
    replica_id: Any,
    path: str,
    items: list[dict[str, Any]],
    *,
    chat: Chat,
    dry_run: bool,
) -> tuple[str, str | None, list[str]]:
    with store.connection() as conn:
        page = _active_pages(conn, paths={path}, project="", related=0)[0]
        page["updated_at"] = conn.execute("SELECT updated_at FROM pages WHERE path = ?", (path,)).fetchone()[0]
    before = str(page["content"].get("body") or "")
    summary, body = _ask(chat, page, items)
    if body == before:
        return "nothing_new", None, []
    risks = {item["risk_class"] for item in items}
    risk = "high" if "high" in risks or len(body) < len(before) / 2 else "medium" if "medium" in risks else "low"
    evidence_ids = [f"curation-patch:{item['patch_id']}" for item in items]
    proposal = {
        "group": path,
        "operation": "update_page",
        "path": path,
        "title": page["title"],
        "page_type": page["page_type"],
        "summary": summary,
        "body": body,
        "tags": page["tags"],
        "source_ids": page["source_ids"],
        "target_path": None,
        "evidence_ids": evidence_ids,
        "reason": f"Merged {len(items)} earlier suggestion(s) that no longer fitted the page.",
        "risk_class": risk,
    }
    diff = list(difflib.unified_diff(before.splitlines(), body.splitlines(), lineterm="", n=0))[2:]
    run_id = uuid5(replica_id, f"wikibricks:local-merge:{page['base_version_id']}:{content_hash(proposal)}")
    if dry_run:
        return "dry_run", str(run_id), diff
    patches = build_patches(
        {"proposals": [proposal]},
        run_id=run_id,
        pages=[page],
        evidence_ids=set(evidence_ids),
        policy=replace(load_policy(), allowed_operations=("update_page",)),
    )
    store_manifest(
        store, build_manifest(replica_id=replica_id, input_watermark=0, patches=patches, run_id=run_id)
    )
    counts = apply_run(store, run_id, policy="safe", created_by="local-curator")["counts"]
    return next(iter(counts)), str(run_id), diff


__all__ = ["run_merge"]
