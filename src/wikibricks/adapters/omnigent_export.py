"""Translate an Omnigent server JSONL export into a shared session."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from wikibricks.models import SessionEvent, SessionRecord


def _timestamp(value: int | float | str | None) -> str | None:
    if value in (None, "", 0):
        return None
    if isinstance(value, str):
        return value
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _message_text(data: dict[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict):
            text = part.get("text")
            if text is None:
                text = part.get("output_text")
            parts.append(str(text or ""))
        else:
            parts.append(str(part))
    return "\n".join(parts).strip()


def _event(data: dict[str, Any], position: int = 0) -> SessionEvent | None:
    item_type = data.get("type")
    metadata: dict[str, Any] = {}
    if item_type == "message":
        role = data.get("role")
        if role not in {"user", "assistant"}:
            return None
        kind = role
        content = _message_text(data)
    elif item_type == "function_call":
        kind = "tool_call"
        arguments = data.get("arguments", "")
        content = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        metadata = {"tool_name": data.get("name", "?"), "call_id": data.get("call_id")}
    elif item_type == "function_call_output":
        kind = "tool_result"
        output = data.get("output", "")
        content = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, sort_keys=True)
        metadata = {"call_id": data.get("call_id")}
    elif item_type == "error":
        kind = "error"
        content = str(data.get("message") or data.get("code") or "error")
    elif item_type == "resource_event":
        kind = "lifecycle"
        content = json.dumps(data, ensure_ascii=False, sort_keys=True)
    else:
        return None
    external_id = str(data.get("id") or "").strip() or f"item-{position}"
    return SessionEvent(
        external_id=external_id,
        kind=kind,
        content=content,
        created_at=_timestamp(data.get("created_at")),
        metadata={key: value for key, value in metadata.items() if value is not None},
    )


def _extract_project_fields(source: dict[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(source, dict):
        return None, None
    project_id = source.get("project_id")
    project_name = source.get("project_name") or source.get("project_label")
    nested = source.get("project")
    if isinstance(nested, dict):
        if not project_id:
            project_id = nested.get("id") or nested.get("project_id")
        if not project_name:
            project_name = (
                nested.get("name")
                or nested.get("label")
                or nested.get("title")
            )
    clean_id = str(project_id).strip() if project_id not in (None, "") else None
    clean_name = str(project_name).strip() if project_name not in (None, "") else None
    return clean_id, clean_name


def export_to_session(
    lines: Iterable[str],
    *,
    user_id: str,
    server: str,
    list_metadata: dict[str, Any] | None = None,
    project_names: Mapping[str, str] | None = None,
) -> SessionRecord | None:
    """Convert one export, or return ``None`` for a non-capturable session.

    ``project_names`` maps Omnigent project IDs to names; it fills in the name only when the
    export and list metadata do not carry one.
    """
    metadata: dict[str, Any] | None = None
    items: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            continue
        if value.get("record_type") == "session_meta":
            metadata = value
        elif value.get("record_type") == "item":
            items.append(value)

    if metadata is None or metadata.get("archived"):
        return None
    if metadata.get("parent_session_id") is not None or metadata.get("sub_agent_name") is not None:
        return None

    events = [
        event
        for position, item in enumerate(items)
        if isinstance(item, dict) and (event := _event(item, position)) is not None
    ]
    if not any(event.kind == "user" and event.content.strip() for event in events):
        return None

    meta_proj_id, meta_proj_name = _extract_project_fields(metadata)
    list_proj_id, list_proj_name = _extract_project_fields(list_metadata)
    project_id = meta_proj_id or list_proj_id
    project_name = meta_proj_name or list_proj_name
    if project_id and not project_name and project_names:
        project_name = project_names.get(project_id)

    session_metadata: dict[str, Any] = {
        "title": metadata.get("title"),
        "omnigent_harness": metadata.get("harness")
        or (list_metadata.get("harness") if isinstance(list_metadata, dict) else None),
        "omnigent_server": server,
    }
    if project_id:
        session_metadata["omnigent_project_id"] = project_id
    if project_name:
        session_metadata["omnigent_project_name"] = project_name

    workspace = metadata.get("workspace")
    if not workspace and isinstance(list_metadata, dict):
        workspace = list_metadata.get("workspace")

    return SessionRecord(
        harness="omnigent",
        external_id=str(metadata.get("id") or ""),
        user_id=user_id,
        agent=metadata.get("agent_name"),
        workspace=workspace,
        started_at=_timestamp(metadata.get("created_at")),
        updated_at=_timestamp(metadata.get("updated_at")),
        events=events,
        metadata=session_metadata,
    )
