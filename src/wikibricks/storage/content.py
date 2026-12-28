"""Canonical hashes and bounded PostgreSQL search chunks."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

if TYPE_CHECKING:
    from psycopg import Connection

MAX_SEARCH_CHUNK_BYTES = 64 * 1024
NO_DECAY_TAGS = frozenset({"no-decay", "evergreen"})
VALID_FRESHNESS_MODES = frozenset({None, "annotate", "rerank"})


class VersionConflictError(RuntimeError):
    """Raised when an optimistic-concurrency page write sees a different current version."""

    def __init__(self, path: str, *, expected_version: int, actual_version: int) -> None:
        self.path = path
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"version conflict for {path}: expected version {expected_version}, "
            f"current version is {actual_version}"
        )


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


def parse_iso_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp string or datetime into a UTC-aware datetime."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("timestamp must be a non-empty ISO-8601 string")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    else:
        raise ValueError("timestamp must be an ISO-8601 string or datetime")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_freshness(freshness: str | None) -> str | None:
    if freshness not in VALID_FRESHNESS_MODES:
        raise ValueError(
            f"freshness must be 'annotate', 'rerank', or None; got {freshness!r}"
        )
    return freshness


def validate_trust_metadata(
    *,
    confidence: Any = None,
    verified_at: Any = None,
    half_life_days: Any = None,
) -> tuple[float | None, str | None, float | None]:
    """Validate optional page trust metadata."""
    validated_confidence: float | None = None
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("confidence must be a float between 0.0 and 1.0")
        conf_val = float(confidence)
        if not math.isfinite(conf_val) or not (0.0 <= conf_val <= 1.0):
            raise ValueError("confidence must be between 0.0 and 1.0")
        validated_confidence = conf_val

    validated_half_life: float | None = None
    if half_life_days is not None:
        if isinstance(half_life_days, bool) or not isinstance(half_life_days, (int, float)):
            raise ValueError("half_life_days must be a positive number")
        hl_val = float(half_life_days)
        if not math.isfinite(hl_val) or hl_val <= 0.0:
            raise ValueError("half_life_days must be greater than 0")
        validated_half_life = hl_val

    validated_verified_at: str | None = None
    if verified_at is not None:
        if not isinstance(verified_at, str) or not verified_at.strip():
            raise ValueError("verified_at must be a valid ISO-8601 timestamp string")
        parse_iso_timestamp(verified_at)
        validated_verified_at = verified_at.strip()

    return validated_confidence, validated_verified_at, validated_half_life


def apply_page_trust(
    content: dict[str, Any],
    *,
    existing_content: dict[str, Any] | None = None,
    confidence: float | None = None,
    verified_at: str | None = None,
    half_life_days: float | None = None,
    write_timestamp: str,
) -> dict[str, Any]:
    """Return a copy of content with validated and merged trust metadata."""
    merged = dict(content)
    effective_conf = confidence if confidence is not None else merged.get("confidence")
    effective_ver = verified_at if verified_at is not None else merged.get("verified_at")
    effective_hl = (
        half_life_days if half_life_days is not None else merged.get("half_life_days")
    )
    val_conf, val_ver, val_hl = validate_trust_metadata(
        confidence=effective_conf,
        verified_at=effective_ver,
        half_life_days=effective_hl,
    )

    prev = existing_content if isinstance(existing_content, dict) else {}
    explicit_conf = confidence is not None or (
        "confidence" in content and content["confidence"] is not None
    )
    explicit_hl = half_life_days is not None or (
        "half_life_days" in content and content["half_life_days"] is not None
    )
    explicit_hl_clear = half_life_days is None and (
        "half_life_days" in content and content["half_life_days"] is None
    )

    if val_conf is not None:
        merged["confidence"] = val_conf
    elif prev.get("confidence") is not None:
        merged["confidence"] = prev["confidence"]
    else:
        merged.pop("confidence", None)

    if val_hl is not None:
        merged["half_life_days"] = val_hl
    elif explicit_hl_clear:
        merged.pop("half_life_days", None)
    elif prev.get("half_life_days") is not None:
        merged["half_life_days"] = prev["half_life_days"]
    else:
        merged.pop("half_life_days", None)

    if val_ver is not None:
        merged["verified_at"] = val_ver
    elif explicit_conf or explicit_hl:
        merged["verified_at"] = write_timestamp
    elif prev.get("verified_at") is not None:
        merged["verified_at"] = prev["verified_at"]
    else:
        merged.pop("verified_at", None)

    return merged


def compute_page_trust(
    content: dict[str, Any] | None,
    fallback_timestamp: str | datetime,
    *,
    tags: Iterable[str] | None = None,
    as_of: str | datetime | None = None,
    stale_threshold: float = 0.5,
) -> dict[str, Any]:
    """Compute deterministic read-time confidence and staleness for a curated page."""
    payload = content if isinstance(content, dict) else {}
    raw_conf = payload.get("confidence")
    confidence = 1.0 if raw_conf is None else float(raw_conf)

    raw_verified = payload.get("verified_at")
    if raw_verified:
        verified_at = str(raw_verified)
    elif isinstance(fallback_timestamp, datetime):
        ts = (
            fallback_timestamp
            if fallback_timestamp.tzinfo is not None
            else fallback_timestamp.replace(tzinfo=timezone.utc)
        )
        verified_at = ts.isoformat()
    else:
        verified_at = str(fallback_timestamp)

    tag_set = {str(tag).strip().lower() for tag in (tags or ())}
    if tag_set & NO_DECAY_TAGS:
        half_life_days: float | None = None
    else:
        raw_hl = payload.get("half_life_days")
        half_life_days = float(raw_hl) if raw_hl is not None else None

    verified_dt = parse_iso_timestamp(verified_at)
    as_of_dt = (
        datetime.now(timezone.utc)
        if as_of is None
        else parse_iso_timestamp(as_of)
    )
    age_days = round(
        max(0.0, (as_of_dt - verified_dt).total_seconds() / 86400.0),
        4,
    )
    if half_life_days is None:
        effective_confidence = round(confidence, 4)
    else:
        effective_confidence = round(
            confidence * (2.0 ** (-age_days / float(half_life_days))),
            4,
        )
    return {
        "confidence": confidence,
        "effective_confidence": effective_confidence,
        "verified_at": verified_at,
        "age_days": age_days,
        "stale": bool(effective_confidence < stale_threshold),
    }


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
