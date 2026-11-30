"""Model proposal validation and deterministic curation-patch planning."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid5

from wikibricks.curation import create_patch
from wikibricks_remote.resources import RemotePolicy

_PROPOSAL_REQUIRED_FIELDS = {
    "group",
    "operation",
    "path",
    "title",
    "page_type",
    "summary",
    "body",
    "tags",
    "source_ids",
    "target_path",
    "evidence_ids",
    "reason",
    "risk_class",
}
_PROPOSAL_FIELDS = _PROPOSAL_REQUIRED_FIELDS | {"link_type"}


def archive_page(
    event_id: UUID,
    version_id: UUID,
    content_hash: str,
    raw_payload: dict[str, Any],
) -> dict[str, Any]:
    payload = dict(raw_payload)
    return {
        "evidence_id": f"archive-event:{event_id}",
        "path": payload["path"],
        "title": payload["title"],
        "page_type": payload["page_type"],
        "content": payload["content"],
        "tags": list(payload.get("tags") or []),
        "source_ids": list(payload.get("source_ids") or []),
        "base_version_id": str(version_id),
        "base_content_hash": content_hash,
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _page_proposal(raw: dict[str, Any]) -> dict[str, Any]:
    summary = str(raw["summary"]).strip()
    body = str(raw["body"]).strip()
    return {
        "title": str(raw["title"]).strip(),
        "page_type": str(raw["page_type"]),
        "content": {"summary": summary, "body": body},
        "content_text": f"{summary}\n\n{body}".strip(),
        "tags": list(raw["tags"]),
        "source_ids": list(raw["source_ids"]),
        "parent_id": None,
        "chunk_index": None,
    }


def _group_key(proposal: Any) -> tuple[str, Any]:
    if not isinstance(proposal, dict):
        return ("<non-dict>", None)
    if "group" not in proposal:
        return ("<missing>", None)
    raw_group = proposal["group"]
    if isinstance(raw_group, str):
        return ("str", raw_group)
    return (type(raw_group).__name__, repr(raw_group))


def _group_label(key: tuple[str, Any], existing: dict[str, str]) -> str:
    kind, value = key
    base = value if kind == "str" else (kind if value is None else f"{kind}:{value}")
    label = base
    suffix = 2
    while label in existing:
        label = f"{base}#{suffix}"
        suffix += 1
    return label


def drop_miscited_groups(
    raw_result: dict[str, Any],
    *,
    pages: list[dict[str, Any]],
    evidence_ids: set[str],
) -> int:
    """Remove every group with a proposal citing evidence outside the request; return the count.

    One miscited proposal no longer discards the model's whole answer. A group goes as a
    whole, so a duplicate merge is never left half applied. `build_patches` still rejects
    anything else that is malformed.
    """
    proposals = raw_result.get("proposals")
    if not isinstance(proposals, list):
        return 0
    known = evidence_ids | {page["evidence_id"] for page in pages}

    def cites_supplied(proposal: Any) -> bool:
        cited = proposal.get("evidence_ids") if isinstance(proposal, dict) else None
        return (
            isinstance(cited, list)
            and bool(cited)
            and all(isinstance(value, str) for value in cited)
            and set(cited) <= known
        )

    miscited = {
        _group_key(proposal)
        for proposal in proposals
        if isinstance(proposal, dict) and not cites_supplied(proposal)
    }
    raw_result["proposals"] = [
        proposal
        for proposal in proposals
        if not (isinstance(proposal, dict) and _group_key(proposal) in miscited)
    ]
    return len(miscited)


def drop_invalid_groups(
    raw_result: dict[str, Any],
    *,
    run_id: UUID,
    pages: list[dict[str, Any]],
    evidence_ids: set[str],
    policy: RemotePolicy,
) -> dict[str, str]:
    """Remove every group `build_patches` would reject; return each group's reason.

    One bad proposal no longer fails the run. A group goes as a whole, so a duplicate
    merge is never left half applied. A malformed answer as a whole still raises.
    """
    proposals = raw_result.get("proposals")
    if set(raw_result) != {"proposals"} or not isinstance(proposals, list):
        return {}
    groups: dict[tuple[str, Any], list[Any]] = {}
    for proposal in proposals:
        groups.setdefault(_group_key(proposal), []).append(proposal)
    rejected: dict[str, str] = {}
    rejected_keys: set[tuple[str, Any]] = set()
    for key, members in groups.items():
        try:
            build_patches(
                {"proposals": members},
                run_id=run_id,
                pages=pages,
                evidence_ids=evidence_ids,
                policy=policy,
            )
        except ValueError as exc:
            rejected_keys.add(key)
            rejected[_group_label(key, rejected)] = str(exc)[:300]
    kept_count = 0
    overflowed = False
    for key, members in groups.items():
        if key in rejected_keys:
            continue
        if overflowed or kept_count + len(members) > policy.max_proposals_per_replica:
            overflowed = True
            rejected_keys.add(key)
            rejected[_group_label(key, rejected)] = "curator output exceeds the proposal limit"
            continue
        kept_count += len(members)
    raw_result["proposals"] = [
        proposal
        for proposal in proposals
        if _group_key(proposal) not in rejected_keys
    ]
    return rejected


def build_patches(
    raw_result: dict[str, Any],
    *,
    run_id: UUID,
    pages: list[dict[str, Any]],
    evidence_ids: set[str],
    policy: RemotePolicy,
) -> list[dict[str, Any]]:
    if set(raw_result) != {"proposals"} or not isinstance(raw_result["proposals"], list):
        raise ValueError("curator output must contain only a proposals array")
    proposals = raw_result["proposals"]
    if len(proposals) > policy.max_proposals_per_replica:
        raise ValueError("curator output exceeds the proposal limit")
    current = {page["path"]: page for page in pages}
    known_evidence = evidence_ids | {page["evidence_id"] for page in pages}
    group_positions: dict[str, int] = {}
    patches = []
    for raw in proposals:
        if (
            not isinstance(raw, dict)
            or not _PROPOSAL_REQUIRED_FIELDS <= set(raw)
            or not set(raw) <= _PROPOSAL_FIELDS
        ):
            raise ValueError("curation proposal fields do not match the schema")
        if not all(
            isinstance(raw[field], str) and raw[field].strip()
            for field in ("group", "operation", "path", "reason", "risk_class")
        ):
            raise ValueError("curation proposal identifiers and reason must be non-empty")
        if not all(
            isinstance(raw[field], list)
            and all(isinstance(value, str) and value for value in raw[field])
            for field in ("tags", "source_ids", "evidence_ids")
        ):
            raise ValueError("curation proposal lists must contain strings")
        operation = str(raw["operation"])
        path = str(raw["path"])
        if operation not in policy.allowed_operations:
            raise ValueError(f"operation is disabled by remote policy: {operation}")
        cited = list(raw["evidence_ids"])
        if not cited or not set(cited) <= known_evidence:
            raise ValueError("curation proposal cites unknown evidence")
        existing = current.get(path)
        link_type = raw.get("link_type")
        if operation == "add_link":
            if not isinstance(link_type, str) or link_type not in policy.allowed_link_types:
                raise ValueError(f"unsupported remote link type: {link_type}")
        elif link_type is not None:
            raise ValueError(f"link type is only valid for add_link: {operation}")
        if operation in {"create_page", "update_page"}:
            if not all(
                isinstance(raw[field], str) and raw[field].strip()
                for field in ("title", "page_type", "summary", "body")
            ):
                raise ValueError("page proposals require title, type, summary, and body")
            if raw["page_type"] not in {"entity", "concept", "synthesis", "comparison"}:
                raise ValueError(f"unsupported page type: {raw['page_type']}")
        if operation == "create_page":
            if existing or raw["target_path"] is not None:
                raise ValueError(f"create_page path already exists: {path}")
            proposal = _page_proposal(raw)
            base_version_id = None
            base_content_hash = None
        elif operation == "update_page":
            if not existing or raw["target_path"] is not None:
                raise ValueError(f"update_page path does not exist: {path}")
            proposal = _page_proposal(raw)
            base_version_id = existing["base_version_id"]
            base_content_hash = existing["base_content_hash"]
        elif operation == "add_link":
            target_path = raw["target_path"]
            if not existing or target_path not in current:
                raise ValueError(f"link paths do not exist: {path} -> {target_path}")
            proposal = {"target_path": target_path, "link_type": link_type}
            base_version_id = existing["base_version_id"]
            base_content_hash = existing["base_content_hash"]
        else:
            target_path = raw["target_path"]
            if not existing or target_path not in current:
                raise ValueError(f"cleanup paths do not exist: {path} -> {target_path}")
            proposal = {"target_path": target_path}
            base_version_id = existing["base_version_id"]
            base_content_hash = existing["base_content_hash"]
        group = str(raw["group"])
        position = group_positions.get(group, 0)
        group_positions[group] = position + 1
        group_id = uuid5(run_id, f"group:{group}")
        patch_id = uuid5(group_id, f"patch:{position}:{_canonical_json(raw)}")
        patches.append(
            create_patch(
                operation=operation,
                path=path,
                proposal=proposal,
                evidence_ids=cited,
                reason=str(raw["reason"]),
                base_version_id=base_version_id,
                base_content_hash=base_content_hash,
                patch_id=patch_id,
                group_id=group_id,
                position=position,
                risk_class=str(raw["risk_class"]),
            )
        )
    return patches
