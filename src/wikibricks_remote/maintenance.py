"""Bounded archive selection and immutable curation-manifest publication."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid5

from psycopg import Connection
from psycopg.types.json import Jsonb

from wikibricks.curation import build_manifest, publish_manifest
from wikibricks.postgres_store import PostgresStore
from wikibricks.remote.lakebase import FIRST_COPY_OF_MESSAGE
from wikibricks_remote.proposals import _canonical_json, archive_page, build_patches, drop_invalid_groups
from wikibricks_remote.resources import (
    RemotePolicy,
    load_prompt,
    load_schema,
)
from wikibricks_remote.search import CandidateSelection

Proposer = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]
CandidateProvider = Callable[
    [UUID, int, list[dict[str, Any]]],
    CandidateSelection,
]
_UNKNOWN_REPLICA = UUID(int=0)
_MAINTENANCE_LOCK_KEY = "wikibricks:remote-maintenance"
_MAX_SUGGESTED_PAGES = 20


def _last_watermark(conn: Connection, replica_id: UUID) -> int:
    row = conn.execute(
        "SELECT max(input_watermark) FROM ("
        "SELECT input_watermark FROM curation_runs WHERE replica_id = %s "
        "UNION ALL SELECT input_watermark FROM remote_maintenance_runs "
        "WHERE replica_id = %s) processed",
        (replica_id, replica_id),
    ).fetchone()
    return int(row[0] or 0)


def _candidate_replicas(
    conn: Connection,
    *,
    maximum: int,
) -> list[tuple[UUID, int, int]]:
    rows = conn.execute(
        "SELECT replica_id, max(local_sequence) FROM archive_events "
        "WHERE replica_id <> %s GROUP BY replica_id ORDER BY replica_id",
        (_UNKNOWN_REPLICA,),
    ).fetchall()
    candidates = []
    for raw_replica_id, raw_watermark in rows:
        replica_id = UUID(str(raw_replica_id))
        last = _last_watermark(conn, replica_id)
        available = int(raw_watermark)
        if available > last:
            candidates.append((replica_id, last, available))
        if len(candidates) == maximum:
            break
    return candidates


def _bounded_evidence(
    conn: Connection,
    *,
    replica_id: UUID,
    after: int,
    through: int,
    policy: RemotePolicy,
) -> tuple[list[dict[str, Any]], int]:
    """Return the next batch of messages and newest page versions, and the watermark it reaches.

    Tool calls, tool output, lifecycle events and receipts are most of the archive and carry
    no curated knowledge. The batch skips them and repeated text, and so does the watermark.
    """
    rows = conn.execute(
        "SELECT event_id, local_sequence, entity_kind, entity_id, version_id, "
        "payload_hash, payload "
        "FROM archive_events e WHERE replica_id = %s AND local_sequence > %s "
        "AND local_sequence <= %s AND ("
        "(entity_kind = 'session_event_version' AND " + FIRST_COPY_OF_MESSAGE + ") "
        "OR (entity_kind = 'page_version' AND NOT EXISTS (SELECT 1 FROM archive_events newer "
        "WHERE newer.replica_id = e.replica_id AND newer.entity_kind = 'page_version' "
        "AND newer.payload->>'path' = e.payload->>'path' "
        "AND newer.local_sequence > e.local_sequence AND newer.local_sequence <= %s))) "
        "ORDER BY local_sequence LIMIT %s",
        (replica_id, after, through, through, policy.max_events_per_replica),
    ).fetchall()
    evidence: list[dict[str, Any]] = []
    used = 0
    for row in rows:
        item = {
            "evidence_id": f"archive-event:{row[0]}",
            "sequence": int(row[1]),
            "entity_kind": row[2],
            "entity_id": str(row[3]),
            "version_id": str(row[4]),
            "payload_hash": row[5],
            "payload": dict(row[6]),
        }
        encoded = _canonical_json(_model_evidence(item, policy.max_event_chars))
        if used + len(encoded) > policy.max_input_chars:
            if evidence:
                return evidence, evidence[-1]["sequence"]
            item["payload"] = {
                "truncated": True,
                "excerpt": encoded[: max(256, policy.max_input_chars // 2)],
            }
            encoded = _canonical_json(item)
        evidence.append(item)
        used += len(encoded)
    if len(rows) == policy.max_events_per_replica:
        return evidence, int(rows[-1][1])
    return evidence, through


def _current_pages(
    conn: Connection,
    *,
    replica_id: UUID,
    watermark: int,
    maximum: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "WITH ranked AS (SELECT event_id, version_id, payload_hash, payload, "
        "row_number() OVER (PARTITION BY payload->>'path' ORDER BY local_sequence DESC) AS rank "
        "FROM archive_events WHERE replica_id = %s AND entity_kind = 'page_version' "
        "AND local_sequence <= %s) SELECT event_id, version_id, payload_hash, payload "
        "FROM ranked WHERE rank = 1 "
        "AND NOT EXISTS (SELECT 1 FROM archive_events receipt "
        "JOIN curation_patches patch ON patch.patch_id = "
        "(receipt.payload->>'patch_id')::uuid "
        "WHERE receipt.replica_id = %s "
        "AND receipt.entity_kind = 'curation_receipt' "
        "AND receipt.local_sequence <= %s "
        "AND receipt.payload->>'status' IN ('applied', 'merged') "
        "AND patch.operation = 'supersede_page' "
        "AND patch.path = ranked.payload->>'path') "
        "ORDER BY payload->>'path' LIMIT %s",
        (replica_id, watermark, replica_id, watermark, maximum),
    ).fetchall()
    pages = []
    for event_id, version_id, content_hash, raw_payload in rows:
        pages.append(
            archive_page(event_id, version_id, content_hash, raw_payload)
        )
    return pages


def _pending_suggestions(conn: Connection, replica_id: UUID) -> list[dict[str, Any]]:
    """Return the published page suggestions the user's machine will apply but has not answered yet."""
    rows = conn.execute(
        "SELECT p.patch_id, p.path, p.base_content_hash, p.proposed_hash, p.proposal "
        "FROM curation_patches p JOIN curation_runs r USING (run_id) "
        "WHERE r.replica_id = %s AND p.operation IN ('create_page', 'update_page') "
        # A group with any higher risk waits for a person, who may reject it.
        "AND NOT EXISTS (SELECT 1 FROM curation_patches other WHERE other.run_id = p.run_id "
        "AND other.group_id = p.group_id AND other.risk_class <> 'low') "
        "AND p.patch_id::text NOT IN (SELECT payload->>'patch_id' FROM archive_events "
        "WHERE replica_id = %s AND entity_kind = 'curation_receipt') "
        "AND (p.operation = 'update_page' OR p.path NOT IN (SELECT payload->>'path' FROM archive_events "
        "WHERE replica_id = %s AND entity_kind = 'page_version')) "
        "ORDER BY r.input_watermark, r.published_at, p.run_id, p.group_id, p.position",
        (replica_id, replica_id, replica_id),
    ).fetchall()
    return [
        {
            "evidence_id": f"curation-patch:{patch_id}",
            "path": path,
            **{key: proposal[key] for key in ("title", "page_type", "content", "tags", "source_ids")},
            "base_version_id": str(patch_id),
            "base_content_hash": proposed_hash,
            "replaces": base_content_hash,
        }
        for patch_id, path, base_content_hash, proposed_hash, proposal in rows
    ]


def _with_suggestions(
    pages: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Show pages as they will be once earlier suggestions apply, so updates chain instead of colliding."""
    current = {page["path"]: page for page in pages}
    created: dict[str, dict[str, Any]] = {}
    for suggestion in suggestions:
        path, replaces = suggestion["path"], suggestion["replaces"]
        page = {key: value for key, value in suggestion.items() if key != "replaces"}
        if replaces is None:
            created.setdefault(path, page)
        else:
            for known in (current, created):
                if path in known and known[path]["base_content_hash"] == replaces:
                    known[path] = {**page, "evidence_id": known[path]["evidence_id"]}
    # Search cannot find a page that is only suggested; its name in the messages can.
    text = _canonical_json([item["payload"] for item in evidence]).lower()

    def mentioned(path: str) -> float:
        words = {word for word in re.split(r"[^a-z0-9]+", path.split("/", 1)[1].lower()) if len(word) > 3}
        return sum(word in text for word in words) / len(words) if words else 0.0

    likely = sorted((path for path in created if path not in current), key=mentioned, reverse=True)
    shown = [created[path] for path in likely[:_MAX_SUGGESTED_PAGES] if mentioned(path) >= 0.6]
    return [*current.values(), *shown]


def _record_run(
    store: PostgresStore,
    *,
    run_id: UUID,
    replica_id: UUID,
    watermark: int,
    input_digest: str,
    status: str,
    proposal_count: int,
    manifest_hash: str | None,
    report: dict[str, Any] | None = None,
) -> None:
    report = {"proposal_count": proposal_count, **(report or {})}
    with store.connection() as conn, conn.transaction():
        conn.execute(
            "INSERT INTO remote_maintenance_runs "
            "(run_id, replica_id, input_watermark, input_digest, status, proposal_count, "
            "manifest_hash, report) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (replica_id, input_watermark) DO NOTHING",
            (
                run_id,
                replica_id,
                watermark,
                input_digest,
                status,
                proposal_count,
                manifest_hash,
                Jsonb(report),
            ),
        )
        stored = conn.execute(
            "SELECT input_digest, status, proposal_count, manifest_hash "
            "FROM remote_maintenance_runs WHERE replica_id = %s AND input_watermark = %s",
            (replica_id, watermark),
        ).fetchone()
        if stored != (input_digest, status, proposal_count, manifest_hash):
            raise RuntimeError("remote maintenance run conflicts with its archive watermark")


# The model cites evidence by ID. Any other UUID beside it (an event's entity or version,
# a page's base version, a search document) invites it to cite the wrong field.
_UNCITABLE_EVIDENCE = frozenset({"entity_id", "version_id", "payload_hash"})
_UNCITABLE_PAGE = frozenset({"base_version_id", "base_content_hash"})
# A message as the model reads it: its text and where it came from.
_MODEL_MESSAGE_FIELDS = frozenset(
    {"kind", "content", "harness", "workspace", "session_external_id", "source_created_at", "metadata"}
)


def _model_evidence(item: dict[str, Any], max_event_chars: int) -> dict[str, Any]:
    view = {key: value for key, value in item.items() if key not in _UNCITABLE_EVIDENCE}
    if item["entity_kind"] == "session_event_version":
        payload = {key: value for key, value in item["payload"].items() if key in _MODEL_MESSAGE_FIELDS}
        content = str(payload.get("content") or "")
        if len(content) > max_event_chars:
            payload.update(content=content[:max_event_chars], content_truncated=True)
        view["payload"] = payload
    return view


def _model_view(request: dict[str, Any], max_event_chars: int) -> dict[str, Any]:
    """Return the request as the model sees it: only IDs it may cite."""
    view = {key: value for key, value in request.items() if key != "replica_id"}
    view["evidence"] = [_model_evidence(item, max_event_chars) for item in request["evidence"]]
    view["current_pages"] = [
        {key: value for key, value in page.items() if key not in _UNCITABLE_PAGE}
        for page in request["current_pages"]
    ]
    view["similarity_candidates"] = [
        {key: value for key, value in group.items() if key != "query_document_id"}
        for group in request["similarity_candidates"]
    ]
    return view


_MODEL_ERRORS = (ValueError, RuntimeError, TimeoutError)


def _propose(proposer: Proposer, view: dict[str, Any]) -> dict[str, Any]:
    """Ask twice: the reply varies between calls, so a retry absorbs a cut-off answer."""
    try:
        return proposer(load_prompt(), view, load_schema())
    except _MODEL_ERRORS:
        return proposer(load_prompt(), view, load_schema())


def run_maintenance(
    store: PostgresStore,
    *,
    policy: RemotePolicy,
    proposer: Proposer,
    candidate_provider: CandidateProvider | None = None,
    refresh_database_url: Callable[[], str] | None = None,
) -> dict[str, Any]:
    store.migrate()
    result: dict[str, Any] = {
        "status": "idle",
        "replicas": 0,
        "published_manifests": 0,
        "proposals": 0,
        "no_changes": 0,
        "dropped_groups": 0,
        "batches": 0,
        "split_batches": 0,
        "pending_sequences": 0,
        "replica_ids": [],
    }
    if candidate_provider is not None:
        result.update(
            search_status="unavailable",
            projected_documents=0,
            embedded_documents=0,
            search_queries=0,
            vector_matches=0,
            keyword_matches=0,
        )
    with store.connection() as lock_conn:
        lock_conn.autocommit = True
        lock_row = lock_conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s))",
            (_MAINTENANCE_LOCK_KEY,),
        ).fetchone()
        if not lock_row or not lock_row[0]:
            result["status"] = "locked"
            return result
        try:
            return _run_maintenance_locked(
                store,
                policy=policy,
                proposer=proposer,
                candidate_provider=candidate_provider,
                refresh_database_url=refresh_database_url,
                result=result,
            )
        finally:
            lock_conn.execute(
                "SELECT pg_advisory_unlock(hashtext(%s))",
                (_MAINTENANCE_LOCK_KEY,),
            )


def _run_maintenance_locked(
    store: PostgresStore,
    *,
    policy: RemotePolicy,
    proposer: Proposer,
    candidate_provider: CandidateProvider | None,
    refresh_database_url: Callable[[], str] | None,
    result: dict[str, Any],
) -> dict[str, Any]:
    with store.connection() as conn:
        candidates = _candidate_replicas(conn, maximum=policy.max_replicas_per_run)
    result["status"] = "idle" if not candidates else "completed"
    deadline = time.monotonic() + policy.max_run_seconds
    for replica_id, previous_watermark, available_watermark in candidates:
        batch_policy = policy
        for _ in range(policy.max_batches_per_replica):
            if time.monotonic() >= deadline:
                break
            if refresh_database_url is not None:
                store.database_url = refresh_database_url()
            with store.connection() as conn:
                evidence, watermark = _bounded_evidence(
                    conn,
                    replica_id=replica_id,
                    after=previous_watermark,
                    through=available_watermark,
                    policy=batch_policy,
                )
                # The newest pages, not those of this batch's watermark: an update to an older
                # copy can no longer be applied.
                pages = _current_pages(
                    conn,
                    replica_id=replica_id,
                    watermark=available_watermark,
                    maximum=policy.max_current_pages,
                )
                suggestions = _pending_suggestions(conn, replica_id)
            similarity_candidates: list[dict[str, Any]] = []
            search_report: dict[str, Any] = {"search_status": "disabled"}
            if candidate_provider is not None:
                selection = candidate_provider(replica_id, available_watermark, evidence)
                if not isinstance(selection, CandidateSelection):
                    raise TypeError("candidate provider must return CandidateSelection")
                if selection.search_status not in {"available", "unavailable"}:
                    raise ValueError("candidate provider returned an invalid search status")
                search_report = {
                    "search_status": selection.search_status,
                    "projected_documents": selection.projected_documents,
                    "embedded_documents": selection.embedded_documents,
                    "search_queries": selection.query_count,
                    "vector_matches": selection.vector_matches,
                    "keyword_matches": selection.keyword_matches,
                }
                if selection.search_status == "available":
                    pages = list(selection.pages)
                    similarity_candidates = list(selection.similarity_candidates)
                    result["search_status"] = "available"
                for field in (
                    "projected_documents",
                    "embedded_documents",
                    "search_queries",
                    "vector_matches",
                    "keyword_matches",
                ):
                    result[field] += int(search_report[field])
            pages = _with_suggestions(pages, suggestions, evidence)
            request = {
                "replica_id": str(replica_id),
                "previous_watermark": previous_watermark,
                "input_watermark": watermark,
                "current_pages": pages,
                "evidence": evidence,
                "similarity_candidates": similarity_candidates,
            }
            input_digest = hashlib.sha256(_canonical_json(request).encode()).hexdigest()
            run_id = uuid5(
                replica_id,
                f"wikibricks:remote-maintenance:{watermark}:{input_digest}",
            )
            # A window of tool output alone still moves the watermark, without a model call.
            raw_result = {"proposals": []}
            if evidence:
                view = _model_view(request, policy.max_event_chars)
                try:
                    raw_result = _propose(proposer, view)
                except _MODEL_ERRORS:
                    if batch_policy is not policy:
                        if result["batches"]:
                            break  # Finished batches are saved; the next run starts here.
                        raise
                    # A shorter window needs a shorter answer.
                    batch_policy = replace(policy, max_input_chars=max(1, policy.max_input_chars // 4))
                    result["split_batches"] += 1
                    continue
            evidence_ids = {item["evidence_id"] for item in evidence}
            dropped = drop_invalid_groups(
                raw_result,
                run_id=run_id,
                pages=pages,
                evidence_ids=evidence_ids,
                policy=policy,
            )
            result["dropped_groups"] += len(dropped)
            if dropped:
                search_report = {**search_report, "dropped_groups": dropped}
            patches = build_patches(
                raw_result,
                run_id=run_id,
                pages=pages,
                evidence_ids=evidence_ids,
                policy=policy,
            )
            manifest_hash = None
            status = "no_changes"
            if patches:
                manifest = build_manifest(
                    replica_id=replica_id,
                    input_watermark=watermark,
                    patches=patches,
                    run_id=run_id,
                )
                publish_manifest(store, manifest)
                manifest_hash = manifest["manifest_hash"]
                status = "published"
                result["published_manifests"] += 1
            else:
                result["no_changes"] += 1
            _record_run(
                store,
                run_id=run_id,
                replica_id=replica_id,
                watermark=watermark,
                input_digest=input_digest,
                status=status,
                proposal_count=len(patches),
                manifest_hash=manifest_hash,
                report=search_report,
            )
            result["batches"] += 1
            batch_policy = policy
            result["proposals"] += len(patches)
            previous_watermark = watermark
            if watermark >= available_watermark:
                break
        result["pending_sequences"] += available_watermark - previous_watermark
        result["replicas"] += 1
        result["replica_ids"].append(str(replica_id))
    if not result["replicas"]:
        result["status"] = "idle"
    return result


__all__ = ["CandidateProvider", "build_patches", "run_maintenance"]
