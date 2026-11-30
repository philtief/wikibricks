"""Canonical hashes and bounded PostgreSQL search chunks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

if TYPE_CHECKING:
    from psycopg import Connection

MAX_SEARCH_CHUNK_BYTES = 64 * 1024


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_page_path(path: str) -> None:
    if not path or "/" not in path:
        raise ValueError("wiki page path must contain a slash")
    if path.startswith("/"):
        raise ValueError(f"invalid wiki page path: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"invalid wiki page path: {path!r}")


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def page_content_hash(
    *,
    title: str,
    page_type: str,
    content: dict[str, Any],
    content_text: str,
    tags: list[str] | None,
    source_ids: list[str] | None,
    parent_id: str | None,
    chunk_index: int | None,
) -> str:
    return canonical_hash(
        {
            "title": title,
            "page_type": page_type,
            "content": content,
            "content_text": content_text,
            "tags": tags or [],
            "source_ids": source_ids,
            "parent_id": parent_id,
            "chunk_index": chunk_index,
        }
    )


def iter_search_chunks(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield character offsets and text under the UTF-8 byte ceiling."""
    start = 0
    length = len(text)
    while start < length:
        end = min(start + MAX_SEARCH_CHUNK_BYTES, length)
        candidate = text[start:end]
        if len(candidate.encode("utf-8")) > MAX_SEARCH_CHUNK_BYTES:
            low, high = start + 1, end
            while low < high:
                middle = (low + high + 1) // 2
                if len(text[start:middle].encode("utf-8")) <= MAX_SEARCH_CHUNK_BYTES:
                    low = middle
                else:
                    high = middle - 1
            end = low
        if end < length:
            paragraph = text.rfind("\n\n", start, end)
            if paragraph > start:
                end = paragraph + 2
        if end <= start:
            end = start + 1
        yield start, end, text[start:end]
        start = end
    if not text:
        yield 0, 0, ""


DEFAULT_ORIGIN_CONFIDENCE: dict[str, float] = {
    "manual": 1.0,
    "extracted": 1.0,
    "curation": 0.85,
    "curate": 0.85,
    "local-curator": 0.85,
    "remote-curator": 0.85,
    "mention": 0.65,
}


def edge_confidence(origin: str, metadata: dict[str, Any] | None = None) -> float:
    """Return numeric confidence for an edge, defaulting by origin when absent."""
    if metadata and "confidence" in metadata:
        raw = metadata["confidence"]
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    return DEFAULT_ORIGIN_CONFIDENCE.get(origin, 0.85)


def merge_edge_confidence(
    existing_origin: str,
    existing_metadata: dict[str, Any] | None,
    incoming_origin: str,
    incoming_metadata: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    """Merge an incoming edge into an existing edge without downgrading confidence."""
    existing_meta = dict(existing_metadata or {})
    incoming_meta = dict(incoming_metadata or {})
    existing_conf = edge_confidence(existing_origin, existing_meta)
    incoming_conf = edge_confidence(incoming_origin, incoming_meta)

    also_seen: set[str] = set()
    for source_meta in (existing_meta, incoming_meta):
        seen_list = source_meta.get("also_seen")
        if isinstance(seen_list, list):
            also_seen.update(str(item) for item in seen_list if item)

    if incoming_conf > existing_conf:
        winner_origin = incoming_origin
        winner_conf = incoming_conf
        merged = {**existing_meta, **incoming_meta}
        if existing_origin != winner_origin:
            also_seen.add(existing_origin)
    else:
        winner_origin = existing_origin
        winner_conf = existing_conf
        merged = dict(existing_meta)
        if incoming_origin == existing_origin:
            for key, value in incoming_meta.items():
                if key not in {"confidence", "also_seen"}:
                    merged[key] = value
        else:
            also_seen.add(incoming_origin)

    also_seen.discard(winner_origin)
    merged["confidence"] = winner_conf
    if also_seen:
        merged["also_seen"] = sorted(also_seen)
    else:
        merged.pop("also_seen", None)
    return winner_origin, merged


def insert_search_chunks(
    conn: Connection,
    table: Literal["page_search_chunks", "session_search_chunks"],
    version_id: UUID,
    text: str,
) -> None:
    if table not in {"page_search_chunks", "session_search_chunks"}:
        raise ValueError(f"unsupported search chunk table: {table}")
    statement = (
        f"INSERT INTO {table} "
        "(version_id, chunk_index, start_offset, end_offset, search_vector) "
        "VALUES (%s, %s, %s, %s, to_tsvector('simple', %s))"
    )
    for index, (start, end, chunk) in enumerate(iter_search_chunks(text)):
        conn.execute(statement, (version_id, index, start, end, chunk))
