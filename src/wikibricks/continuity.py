"""Deterministic project checkpoints (handoff) and bounded resume briefings."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from wikibricks.config import WikiBricksConfig
from wikibricks.projects import (
    AmbiguousProjectError,
    project_membership,
    resolve_project,
    validate_project_key,
)
from wikibricks.storage.content import (
    VersionConflictError,
    compute_page_trust,
    parse_iso_timestamp,
    validate_page_path,
)

MAX_SUMMARY_CHARS = 280
MAX_CHECKPOINT_BODY_CHARS = 4000
MAX_CHECKPOINT_REFERENCES = 5
DEFAULT_BRIEFING_CHARS = 2000
DEFAULT_BRIEFING_REFERENCES = 5
SYNC_NOTICE = (
    "Stored as a wiki page; ordinary wiki pages participate in any configured archive sync."
)

_CHECKPOINT_HEADING_RE = re.compile(
    r"^##\s+(Key points|Decisions?|Completed|Open(?:\s+items|\s+questions)?|Next\s+action|Sources)\s*$",
    flags=re.IGNORECASE | re.MULTILINE,
)
_TRANSCRIPT_MARKERS = ("[tool_call]", "[tool_result]", '"record_type":"item"', '"record_type": "item"')


def is_checkpoint_path(path: str) -> bool:
    """Return True if path targets a project checkpoint (`projects/<key>/handoff`)."""
    parts = path.split("/")
    return len(parts) == 3 and parts[0] == "projects" and parts[2] == "handoff"


def checkpoint_project_key(path: str) -> str:
    """Extract and validate the project key from `projects/<key>/handoff`."""
    validate_page_path(path)
    parts = path.split("/")
    if not (len(parts) == 3 and parts[0] == "projects" and parts[2] == "handoff"):
        raise ValueError(
            f"checkpoint path must have the form 'projects/<key>/handoff', got {path!r}"
        )
    return validate_project_key(parts[1])


def _clean_items(value: Any, field_name: str, *, max_items: int = 20) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field_name} must be a list of strings")
    cleaned = [item.strip() for item in value if item.strip()]
    if len(cleaned) > max_items:
        raise ValueError(f"{field_name} must contain at most {max_items} items")
    return cleaned


def _reject_transcript_dump(text: str) -> None:
    lowered = text.lower()
    for marker in _TRANSCRIPT_MARKERS:
        if marker in lowered:
            raise ValueError(
                "checkpoints store intentional work summaries, not raw transcripts or tool dumps"
            )


def _validate_summary(summary: Any) -> str:
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("checkpoint summary must be a non-empty string")
    cleaned = " ".join(summary.strip().split())
    if len(cleaned) > MAX_SUMMARY_CHARS:
        raise ValueError(
            f"checkpoint summary must be at most {MAX_SUMMARY_CHARS} characters"
        )
    _reject_transcript_dump(cleaned)
    return cleaned


def _validate_harness(harness: Any) -> str | None:
    if harness is None:
        return None
    if not isinstance(harness, str) or not harness.strip():
        raise ValueError("harness must be a non-empty string or null")
    cleaned = harness.strip()
    if len(cleaned) > 64:
        raise ValueError("harness name is too long")
    return cleaned


def _validate_source_paths(
    store: Any,
    source_paths: Any,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Validate up to 5 source references; return (paths, curated_pages, session_paths)."""
    if source_paths is None:
        return [], [], []
    if not isinstance(source_paths, list) or not all(
        isinstance(item, str) for item in source_paths
    ):
        raise ValueError("source_paths must be a list of path strings")
    deduped = list(dict.fromkeys(item.strip() for item in source_paths if item.strip()))
    if len(deduped) > MAX_CHECKPOINT_REFERENCES:
        raise ValueError(
            f"checkpoint source_paths must contain at most {MAX_CHECKPOINT_REFERENCES} references"
        )
    curated_pages: list[dict[str, Any]] = []
    session_paths: list[str] = []
    for path in deduped:
        validate_page_path(path)
        found = store.read_page(path)
        if not found:
            raise ValueError(f"referenced source path does not exist: {path}")
        if found.get("page_type") == "session":
            session_paths.append(found["path"])
        elif found.get("page_type") != "archive" and found.get("page_id"):
            curated_pages.append(found)
    return deduped, curated_pages, session_paths


def render_checkpoint_markdown(
    *,
    summary: str,
    completed: list[str] | None = None,
    open_items: list[str] | None = None,
    decisions: list[str] | None = None,
    next_action: str | None = None,
    source_paths: list[str] | None = None,
    harness: str | None = None,
) -> str:
    """Render canonical checkpoint Markdown shared by CLI and MCP entry points."""
    completed_list = list(completed or [])
    open_list = list(open_items or [])
    decision_list = list(decisions or [])
    sources_list = list(source_paths or [])

    sections: list[str] = []
    if decision_list:
        sections.append(
            "## Decisions\n" + "\n".join(f"- {item}" for item in decision_list)
        )
    if completed_list:
        sections.append(
            "## Completed\n" + "\n".join(f"- {item}" for item in completed_list)
        )
    if open_list:
        sections.append(
            "## Open items\n" + "\n".join(f"- {item}" for item in open_list)
        )
    if next_action:
        sections.append(f"## Next action\n{next_action.strip()}")
    if sources_list:
        sections.append(
            "## Sources\n" + "\n".join(f"- `{path}`" for path in sources_list)
        )
    if not sections:
        sections.append(f"## Completed\n- {summary}")

    body = "\n\n".join(sections)
    if len(body) >= 1000:
        key_bullets: list[str] = [f"- Summary: {summary}"]
        if decision_list:
            key_bullets.append(f"- Decision: {decision_list[0]}")
        if next_action:
            key_bullets.append(f"- Next action: {next_action.strip()}")
        if open_list:
            key_bullets.append(f"- Open: {open_list[0]}")
        if completed_list and len(key_bullets) < 3:
            key_bullets.append(f"- Completed: {completed_list[0]}")
        if harness and len(key_bullets) < 3:
            key_bullets.append(f"- Harness: {harness}")
        while len(key_bullets) < 3:
            key_bullets.append("- Checkpoint recorded for handoff.")
        body = "## Key points\n" + "\n".join(key_bullets[:7]) + "\n\n" + body

    if len(body) > MAX_CHECKPOINT_BODY_CHARS:
        raise ValueError(
            f"checkpoint body must be at most {MAX_CHECKPOINT_BODY_CHARS} characters"
        )
    return body


def parse_checkpoint_markdown(body: str) -> dict[str, Any]:
    """Parse canonical checkpoint sections back into structured fields."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            heading = match.group(1).strip().lower()
            if heading in {"open", "open items", "open questions"}:
                current = "open"
            elif heading in {"decision", "decisions"}:
                current = "decisions"
            elif heading == "completed":
                current = "completed"
            elif heading == "next action":
                current = "next_action"
            elif heading == "sources":
                current = "sources"
            elif heading == "key points":
                current = "key_points"
            else:
                current = heading
            sections.setdefault(current, [])
            continue
        if current is not None:
            stripped = line.strip()
            if stripped:
                sections[current].append(stripped)

    def _bullets(name: str) -> list[str]:
        items: list[str] = []
        for raw in sections.get(name, []):
            cleaned = re.sub(r"^[-*]\s+", "", raw).strip()
            if cleaned:
                items.append(cleaned)
        return items

    next_lines = _bullets("next_action")
    next_action = next_lines[0] if next_lines else None
    sources = [item.strip("` ") for item in _bullets("sources")]
    return {
        "decisions": _bullets("decisions"),
        "completed": _bullets("completed"),
        "open": _bullets("open"),
        "next_action": next_action,
        "sources": sources,
    }


def _validate_checkpoint_body(body: Any) -> str:
    if not isinstance(body, str) or not body.strip():
        raise ValueError("checkpoint body must be a non-empty string")
    cleaned = body.strip()
    if len(cleaned) > MAX_CHECKPOINT_BODY_CHARS:
        raise ValueError(
            f"checkpoint body must be at most {MAX_CHECKPOINT_BODY_CHARS} characters"
        )
    _reject_transcript_dump(cleaned)
    if not _CHECKPOINT_HEADING_RE.search(cleaned):
        raise ValueError(
            "checkpoint body must include a structured heading such as "
            "'## Completed', '## Open items', '## Next action', or '## Decisions'"
        )
    if len(cleaned) >= 1000 and not cleaned.startswith("## Key points"):
        raise ValueError(
            "checkpoint body of 1,000 characters or more must open with '## Key points'"
        )
    return cleaned


def write_checkpoint_page(
    client: Any,
    *,
    path: str,
    title: str,
    summary: str,
    body: str,
    page_type: str = "concept",
    tags: list[str] | None = None,
    created_by: str = "agent",
    expected_version: int | None = None,
    source_paths: list[str] | None = None,
    harness: str | None = None,
    structured: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and atomically write a guarded project checkpoint page."""
    project_key = checkpoint_project_key(path)
    if expected_version is None:
        raise ValueError(
            "expected_version is required for checkpoint writes (use 0 for a new checkpoint)"
        )
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
        raise ValueError("expected_version must be a non-negative integer")
    if page_type != "concept":
        raise ValueError("checkpoint page_type must be 'concept'")

    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("checkpoint title must be non-empty")
    clean_summary = _validate_summary(summary)
    clean_body = _validate_checkpoint_body(body)
    clean_harness = _validate_harness(harness)
    validated_sources, curated_pages, _session_paths = _validate_source_paths(
        client.store, source_paths
    )

    parsed = parse_checkpoint_markdown(clean_body)
    if structured is not None:
        decisions = list(structured.get("decisions") or [])
        completed = list(structured.get("completed") or [])
        open_items = list(structured.get("open") or [])
        next_action = structured.get("next_action")
    else:
        decisions = parsed["decisions"]
        completed = parsed["completed"]
        open_items = parsed["open"]
        next_action = parsed["next_action"]

    merged_tags = list(
        dict.fromkeys([*(tags or []), "handoff", f"project:{project_key}"])
    )
    content: dict[str, Any] = {
        "summary": clean_summary,
        "body": clean_body,
        "project_key": project_key,
        "completed": completed,
        "open": open_items,
        "decisions": decisions,
        "next_action": next_action,
        "source_paths": validated_sources,
    }
    if clean_harness is not None:
        content["harness"] = clean_harness

    message = client.write_page(
        path,
        clean_title,
        content,
        page_type="concept",
        created_by=created_by,
        tags=merged_tags,
        source_ids=validated_sources or None,
        expected_version=expected_version,
    )
    status = "unchanged" if message.startswith("Wiki page unchanged:") else "ok"
    state = client.store.current_page_state(path)
    version = int(state["version"]) if state else 1
    # Only link curated wiki pages as page edges — never create invalid page links for sessions.
    if status == "ok" and state and curated_pages:
        client.commit_edges(
            [
                {
                    "source_page_id": state["page_id"],
                    "target_page_id": target["page_id"],
                    "link_type": "cites",
                    "origin": "manual",
                }
                for target in curated_pages
                if target["page_id"] != state["page_id"]
            ]
        )
    return {
        "path": path,
        "project_key": project_key,
        "status": status,
        "version": version,
        "harness": clean_harness,
        "source_paths": validated_sources,
        "sync_note": SYNC_NOTICE,
    }


def save_handoff(
    client: Any,
    *,
    project: str,
    payload: dict[str, Any],
    created_by: str = "cli",
    config: WikiBricksConfig | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Validate structured CLI handoff JSON and save the canonical checkpoint page."""
    if not isinstance(payload, dict):
        raise ValueError("handoff input must be a JSON object")
    allowed = {
        "expected_version",
        "summary",
        "completed",
        "open",
        "decisions",
        "next_action",
        "source_paths",
        "harness",
        "title",
    }
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"unknown handoff fields: {', '.join(unknown)}")

    with client.store.connection() as conn:
        resolution = resolve_project(conn, project=project, config=config, home=home)
    if resolution.ambiguous:
        raise AmbiguousProjectError(resolution)
    if resolution.resolved and resolution.project_key:
        project_key = resolution.project_key
        project_label = resolution.label or project_key
    else:
        project_key = validate_project_key(project)
        project_label = project_key

    if "expected_version" not in payload:
        raise ValueError("expected_version is required (use 0 for a new handoff)")
    expected_version = payload["expected_version"]
    summary = _validate_summary(payload.get("summary"))
    completed = _clean_items(payload.get("completed"), "completed")
    open_items = _clean_items(payload.get("open"), "open")
    decisions = _clean_items(payload.get("decisions"), "decisions")
    raw_next = payload.get("next_action")
    if raw_next is not None and not isinstance(raw_next, str):
        raise ValueError("next_action must be a string or null")
    next_action = raw_next.strip() if isinstance(raw_next, str) and raw_next.strip() else None
    if next_action:
        _reject_transcript_dump(next_action)
    harness = _validate_harness(payload.get("harness"))
    raw_sources = payload.get("source_paths")
    validated_sources, _curated, _sessions = _validate_source_paths(client.store, raw_sources)

    body = render_checkpoint_markdown(
        summary=summary,
        completed=completed,
        open_items=open_items,
        decisions=decisions,
        next_action=next_action,
        source_paths=validated_sources,
        harness=harness,
    )
    title = str(payload.get("title") or f"{project_label} handoff").strip()
    return write_checkpoint_page(
        client,
        path=f"projects/{project_key}/handoff",
        title=title,
        summary=summary,
        body=body,
        page_type="concept",
        tags=["handoff", f"project:{project_key}"],
        created_by=created_by,
        expected_version=expected_version,
        source_paths=validated_sources,
        harness=harness,
        structured={
            "decisions": decisions,
            "completed": completed,
            "open": open_items,
            "next_action": next_action,
        },
    )


def _iso_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    try:
        return parse_iso_timestamp(str(value)).isoformat()
    except ValueError:
        return str(value)


def _parse_json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            return {}
    return {}


def _parse_json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x) for x in value]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except (ValueError, TypeError):
            return []
    return []


def render_resume_text(briefing: dict[str, Any], *, max_chars: int = DEFAULT_BRIEFING_CHARS) -> str:
    """Render a concise plain-text briefing strictly capped at max_chars."""
    status = briefing.get("status")
    if status == "ambiguous":
        lines = [f"Ambiguous project ({briefing['project']['reason']}). Choose one explicit key:"]
        for cand in briefing.get("candidates", [])[:10]:
            extra = f" [{cand['omnigent_server']}]" if cand.get("omnigent_server") else ""
            if cand.get("workspaces"):
                extra = f" [{cand['workspaces'][0]}]"
            lines.append(f"- {cand['project_key']}: {cand['label']}{extra}")
        return "\n".join(lines)[:max_chars]

    proj = briefing.get("project") or {}
    label = proj.get("label") or briefing.get("project_key") or "unknown"
    key = briefing.get("project_key") or proj.get("project_key") or label
    if status == "empty":
        return f"Project: {label} ({key})\nNo recorded memory yet."[:max_chars]

    lines = [f"Project: {label} ({key})"]
    meta_parts: list[str] = []
    if briefing.get("last_activity_at"):
        meta_parts.append(f"Last activity: {briefing['last_activity_at']}")
    if briefing.get("source_harness"):
        meta_parts.append(f"Harness: {briefing['source_harness']}")
    if briefing.get("version"):
        meta_parts.append(f"Handoff v{briefing['version']}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    if briefing.get("summary"):
        lines.append(f"Summary: {briefing['summary']}")
    if briefing.get("decisions"):
        lines.append("Decisions:")
        for item in briefing["decisions"][:4]:
            lines.append(f"- {item}")
    if briefing.get("open_items"):
        lines.append("Open:")
        for item in briefing["open_items"][:4]:
            lines.append(f"- {item}")
    if briefing.get("next_action"):
        lines.append(f"Next action: {briefing['next_action']}")
    if briefing.get("references"):
        lines.append("Evidence:")
        for ref in briefing["references"][:DEFAULT_BRIEFING_REFERENCES]:
            when = f" ({ref['updated_at'][:10]})" if ref.get("updated_at") else ""
            lines.append(f"- {ref['path']}: {ref['title']}{when}")
    if briefing.get("warnings"):
        lines.append("Warnings:")
        for warn in briefing["warnings"][:5]:
            lines.append(f"- [{warn['kind']}] {warn['message']}")

    rendered = "\n".join(lines)
    if len(rendered) <= max_chars:
        return rendered
    return rendered[: max_chars - 3].rstrip() + "..."


def build_resume_briefing(
    store: Any,
    *,
    project: str,
    query: str | None = None,
    max_chars: int = DEFAULT_BRIEFING_CHARS,
    max_references: int = DEFAULT_BRIEFING_REFERENCES,
    as_of: str | None = None,
    config: WikiBricksConfig | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Build a deterministic, strictly scoped resume briefing without model calls."""
    as_of_dt = parse_iso_timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
    if hasattr(store, "store"):
        store = store.store

    with store.connection() as conn:
        resolution = resolve_project(conn, project=project, config=config, home=home)
        if resolution.ambiguous:
            payload: dict[str, Any] = {
                "status": "ambiguous",
                "project": resolution.to_dict(),
                "project_key": None,
                "version": 0,
                "last_activity_at": None,
                "source_harness": None,
                "summary": None,
                "decisions": [],
                "completed": [],
                "open_items": [],
                "next_action": None,
                "references": [],
                "warnings": [
                    {
                        "kind": "ambiguous_project",
                        "message": (
                            f"Project selection is ambiguous ({resolution.reason}); "
                            "choose an explicit project key."
                        ),
                    }
                ],
                "candidates": [c.to_dict() for c in resolution.candidates],
            }
            payload["briefing"] = render_resume_text(payload, max_chars=max_chars)
            return payload

        if not resolution.resolved or resolution.project_key is None:
            payload = {
                "status": "empty",
                "project": resolution.to_dict(),
                "project_key": str(project).strip() or None,
                "version": 0,
                "last_activity_at": None,
                "source_harness": None,
                "summary": None,
                "decisions": [],
                "completed": [],
                "open_items": [],
                "next_action": None,
                "references": [],
                "warnings": [],
                "candidates": [],
            }
            payload["briefing"] = render_resume_text(payload, max_chars=max_chars)
            return payload

        key = resolution.project_key
        membership = project_membership(conn, key, config=config, home=home)
        handoff_path = f"projects/{key}/handoff"

        # Direct handoff lookup works even before full-text maintenance.
        is_pg = type(conn).__module__.startswith("psycopg")
        ph = "%s" if is_pg else "?"
        handoff_row = conn.execute(
            "SELECT p.page_id, p.path, v.title, v.page_type, v.content, v.tags, "
            "v.version, p.updated_at, p.created_at, v.created_by "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            f"WHERE p.path = {ph} AND p.status = 'active'",
            (handoff_path,),
        ).fetchone()

        member_pages: dict[str, dict[str, Any]] = {}
        if membership.page_ids:
            page_rows = conn.execute(
                "SELECT p.page_id, p.path, v.title, v.page_type, v.content, v.tags, "
                "v.version, p.updated_at, p.created_at, v.created_by "
                "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
                "WHERE p.status = 'active'"
            ).fetchall()
            for row in page_rows:
                pid = str(row[0])
                if pid not in membership.page_ids:
                    continue
                content = _parse_json_obj(row[4])
                tags = _parse_json_list(row[5])
                updated_at = _iso_str(row[7] or row[8])
                trust = compute_page_trust(
                    content,
                    updated_at or as_of_dt,
                    tags=tags,
                    as_of=as_of_dt,
                )
                member_pages[str(row[1])] = {
                    "page_id": pid,
                    "path": str(row[1]),
                    "title": str(row[2]),
                    "page_type": str(row[3]),
                    "content": content,
                    "tags": tags,
                    "version": int(row[6]),
                    "updated_at": updated_at,
                    "created_by": str(row[9]),
                    **trust,
                }

        member_sessions: list[dict[str, Any]] = []
        if membership.session_ids:
            session_rows = conn.execute(
                "SELECT session_id, page_path, title, harness, workspace, "
                "COALESCE(source_updated_at, updated_at), metadata "
                "FROM sessions ORDER BY COALESCE(source_updated_at, updated_at) DESC, session_id"
            ).fetchall()
            for row in session_rows:
                sid = str(row[0])
                if sid not in membership.session_ids:
                    continue
                meta = _parse_json_obj(row[6])
                runtime = str(meta.get("omnigent_harness") or row[3])
                member_sessions.append(
                    {
                        "session_id": sid,
                        "path": str(row[1]),
                        "title": str(row[2]),
                        "harness": runtime,
                        "source_harness": str(row[3]),
                        "workspace": row[4],
                        "updated_at": _iso_str(row[5]),
                    }
                )

        # Contradictions restricted strictly to pages within this project.
        contradictions: dict[str, set[str]] = {}
        if membership.page_ids:
            link_rows = conn.execute(
                "SELECT src.page_id, src.path, tgt.page_id, tgt.path "
                "FROM links l "
                "JOIN pages src ON src.page_id = l.source_page_id "
                "JOIN pages tgt ON tgt.page_id = l.target_page_id "
                "WHERE l.link_type = 'contradicts' "
                "AND src.status = 'active' AND tgt.status = 'active'"
            ).fetchall()
            for src_id, src_path, tgt_id, tgt_path in link_rows:
                if str(src_id) in membership.page_ids and str(tgt_id) in membership.page_ids:
                    if src_path != tgt_path:
                        contradictions.setdefault(str(src_path), set()).add(str(tgt_path))
                        contradictions.setdefault(str(tgt_path), set()).add(str(src_path))

    # Optional query-based ranking within project scope.
    query_hits: list[dict[str, Any]] = []
    if query and query.strip():
        query_hits = store.search(
            query.strip(),
            num_results=10,
            project=key,
            as_of=as_of_dt.isoformat(),
        )

    handoff_page: dict[str, Any] | None = None
    if handoff_row is not None:
        h_content = _parse_json_obj(handoff_row[4])
        h_tags = _parse_json_list(handoff_row[5])
        h_updated = _iso_str(handoff_row[7] or handoff_row[8])
        h_trust = compute_page_trust(
            h_content,
            h_updated or as_of_dt,
            tags=h_tags,
            as_of=as_of_dt,
        )
        handoff_page = {
            "page_id": str(handoff_row[0]),
            "path": str(handoff_row[1]),
            "title": str(handoff_row[2]),
            "page_type": str(handoff_row[3]),
            "content": h_content,
            "tags": h_tags,
            "version": int(handoff_row[6]),
            "updated_at": h_updated,
            "created_by": str(handoff_row[9]),
            **h_trust,
        }
        member_pages[handoff_page["path"]] = handoff_page

    if not handoff_page and not member_pages and not member_sessions:
        payload = {
            "status": "empty",
            "project": resolution.to_dict(),
            "project_key": key,
            "version": 0,
            "last_activity_at": None,
            "source_harness": None,
            "summary": None,
            "decisions": [],
            "completed": [],
            "open_items": [],
            "next_action": None,
            "references": [],
            "warnings": [],
            "candidates": [],
        }
        payload["briefing"] = render_resume_text(payload, max_chars=max_chars)
        return payload

    if query and query.strip() and not query_hits and not handoff_page:
        payload = {
            "status": "empty",
            "project": resolution.to_dict(),
            "project_key": key,
            "version": 0,
            "last_activity_at": None,
            "source_harness": None,
            "summary": None,
            "decisions": [],
            "completed": [],
            "open_items": [],
            "next_action": None,
            "references": [],
            "warnings": [],
            "candidates": [],
        }
        payload["briefing"] = render_resume_text(payload, max_chars=max_chars)
        return payload

    # Determine last meaningful activity across handoff, scoped pages, and scoped sessions.
    timestamps: list[tuple[datetime, str]] = []
    for page in member_pages.values():
        if page.get("updated_at"):
            timestamps.append((parse_iso_timestamp(page["updated_at"]), page["updated_at"]))
    for sess in member_sessions:
        if sess.get("updated_at"):
            timestamps.append((parse_iso_timestamp(sess["updated_at"]), sess["updated_at"]))
    timestamps.sort(key=lambda item: item[0], reverse=True)
    last_activity_at = timestamps[0][1] if timestamps else None

    # Extract structured fields from handoff first, then scoped pages.
    decisions: list[str] = []
    completed: list[str] = []
    open_items: list[str] = []
    next_action: str | None = None
    summary: str | None = None
    source_harness: str | None = None
    version = 0

    if handoff_page is not None:
        version = handoff_page["version"]
        hc = handoff_page["content"]
        parsed_h = parse_checkpoint_markdown(str(hc.get("body") or ""))
        summary = str(hc.get("summary") or "").strip() or None
        decisions.extend(hc.get("decisions") or parsed_h["decisions"])
        completed.extend(hc.get("completed") or parsed_h["completed"])
        open_items.extend(hc.get("open") or parsed_h["open"])
        raw_next = hc.get("next_action") if "next_action" in hc else parsed_h["next_action"]
        next_action = str(raw_next).strip() if raw_next else None
        source_harness = str(hc.get("harness") or "").strip() or None

    if source_harness is None and member_sessions:
        source_harness = member_sessions[0]["harness"]

    # Rank non-handoff scoped pages: query hits first, then topic/decision pages by recency.
    query_page_order = [
        hit["path"]
        for hit in query_hits
        if hit["page_type"] != "session" and hit["path"] in member_pages
    ]
    other_pages = sorted(
        (
            page
            for path, page in member_pages.items()
            if path != handoff_path and path not in query_page_order
        ),
        key=lambda p: (
            p["path"] != resolution.topic_path,
            -(parse_iso_timestamp(p["updated_at"]).timestamp() if p.get("updated_at") else 0.0),
            p["path"],
        ),
    )
    ordered_pages = [member_pages[p] for p in query_page_order if p != handoff_path] + other_pages

    for page in ordered_pages:
        page_summary = str(page["content"].get("summary") or "").strip()
        if summary is None and page_summary:
            summary = page_summary
        is_decision = (
            "decision" in page["tags"]
            or page["path"].startswith("decisions/")
            or page["path"] == resolution.topic_path
        )
        if is_decision and page_summary and page_summary not in decisions:
            decisions.append(page_summary)

    if summary is None and member_sessions:
        summary = member_sessions[0]["title"]

    # Build bounded, deduplicated references (strictly scoped to this project).
    references: list[dict[str, Any]] = []
    seen_ref_paths: set[str] = set()

    def _add_ref(ref: dict[str, Any]) -> None:
        if len(references) >= max_references or ref["path"] in seen_ref_paths:
            return
        seen_ref_paths.add(ref["path"])
        references.append(ref)

    if handoff_page is not None:
        _add_ref(
            {
                "path": handoff_page["path"],
                "title": handoff_page["title"],
                "kind": "handoff",
                "version": handoff_page["version"],
                "updated_at": handoff_page["updated_at"],
                "harness": handoff_page["content"].get("harness"),
                "available": True,
            }
        )
        for spath in handoff_page["content"].get("source_paths") or []:
            if spath in member_pages:
                p = member_pages[spath]
                _add_ref(
                    {
                        "path": p["path"],
                        "title": p["title"],
                        "kind": p["page_type"],
                        "version": p["version"],
                        "updated_at": p["updated_at"],
                        "harness": None,
                        "available": True,
                    }
                )
            else:
                matched_sess = next((s for s in member_sessions if s["path"] == spath), None)
                if matched_sess is not None:
                    _add_ref(
                        {
                            "path": matched_sess["path"],
                            "title": matched_sess["title"],
                            "kind": "session",
                            "version": 1,
                            "updated_at": matched_sess["updated_at"],
                            "harness": matched_sess["harness"],
                            "available": True,
                        }
                    )

    for page in ordered_pages:
        _add_ref(
            {
                "path": page["path"],
                "title": page["title"],
                "kind": page["page_type"],
                "version": page["version"],
                "updated_at": page["updated_at"],
                "harness": None,
                "available": True,
            }
        )

    query_session_paths = {
        hit["path"] for hit in query_hits if hit["page_type"] == "session"
    }
    ordered_sessions = sorted(
        member_sessions,
        key=lambda s: (
            s["path"] not in query_session_paths,
            -(parse_iso_timestamp(s["updated_at"]).timestamp() if s.get("updated_at") else 0.0),
            s["path"],
        ),
    )
    for sess in ordered_sessions:
        _add_ref(
            {
                "path": sess["path"],
                "title": sess["title"],
                "kind": "session",
                "version": 1,
                "updated_at": sess["updated_at"],
                "harness": sess["harness"],
                "available": True,
            }
        )

    # Build distinct warnings: stale, contradiction, newer_activity.
    warnings: list[dict[str, Any]] = []
    for page in sorted(member_pages.values(), key=lambda p: p["path"]):
        if page.get("stale"):
            warnings.append(
                {
                    "kind": "stale",
                    "path": page["path"],
                    "verified_at": page.get("verified_at"),
                    "effective_confidence": page.get("effective_confidence"),
                    "message": (
                        f"Page {page['path']} may be stale "
                        f"(verified {page.get('verified_at')}, "
                        f"confidence {page.get('effective_confidence')})."
                    ),
                }
            )
    for path in sorted(contradictions):
        others = sorted(contradictions[path])
        warnings.append(
            {
                "kind": "contradiction",
                "path": path,
                "contradicted_by": others,
                "message": f"Explicit contradiction recorded between {path} and {', '.join(others)}.",
            }
        )
    if handoff_page is not None and handoff_page.get("updated_at"):
        handoff_dt = parse_iso_timestamp(handoff_page["updated_at"])
        newer_sources: list[tuple[datetime, str, str]] = []
        for sess in member_sessions:
            if sess.get("updated_at"):
                sdt = parse_iso_timestamp(sess["updated_at"])
                if sdt > handoff_dt:
                    newer_sources.append((sdt, sess["path"], sess["updated_at"]))
        for path, page in member_pages.items():
            if path != handoff_path and page.get("updated_at"):
                pdt = parse_iso_timestamp(page["updated_at"])
                if pdt > handoff_dt:
                    newer_sources.append((pdt, path, page["updated_at"]))
        if newer_sources:
            newer_sources.sort(key=lambda item: item[0], reverse=True)
            newest_dt, newest_path, newest_iso = newer_sources[0]
            warnings.append(
                {
                    "kind": "newer_activity",
                    "path": newest_path,
                    "activity_at": newest_iso,
                    "handoff_at": handoff_page["updated_at"],
                    "count": len(newer_sources),
                    "message": (
                        f"Newer activity recorded ({newest_path} at {newest_iso}) after handoff "
                        f"({handoff_page['updated_at']}); newer activity alone does not prove a "
                        "recorded decision is wrong."
                    ),
                }
            )

    payload = {
        "status": "ok",
        "project": resolution.to_dict(),
        "project_key": key,
        "version": version,
        "last_activity_at": last_activity_at,
        "source_harness": source_harness,
        "summary": summary,
        "decisions": decisions[:5],
        "completed": completed[:5],
        "open_items": open_items[:5],
        "next_action": next_action,
        "references": references[:max_references],
        "warnings": warnings,
        "candidates": [],
    }
    payload["briefing"] = render_resume_text(payload, max_chars=max_chars)
    return payload


__all__ = [
    "DEFAULT_BRIEFING_CHARS",
    "DEFAULT_BRIEFING_REFERENCES",
    "MAX_CHECKPOINT_BODY_CHARS",
    "MAX_CHECKPOINT_REFERENCES",
    "MAX_SUMMARY_CHARS",
    "SYNC_NOTICE",
    "VersionConflictError",
    "build_resume_briefing",
    "checkpoint_project_key",
    "is_checkpoint_path",
    "parse_checkpoint_markdown",
    "render_checkpoint_markdown",
    "render_resume_text",
    "save_handoff",
    "write_checkpoint_page",
]
