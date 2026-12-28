"""Shared project identity resolution and membership scoping."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from wikibricks.config import WikiBricksConfig, load_config
from wikibricks.curation.backlog import (
    _normalize,
    _normalized_name,
    _unrouted_workspace,
)
from wikibricks.storage.content import validate_page_path

VALID_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


OMNIGENT_LABEL_SOURCE = "omnigent_server"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_project_key(key: str) -> str:
    """Validate and return a single-segment stable project key."""
    if not isinstance(key, str):
        raise ValueError("project key must be a string")
    cleaned = key.strip()
    if not VALID_PROJECT_KEY_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid project key {key!r}: expected lowercase letters, digits, and hyphens (1-64 chars)"
        )
    return cleaned


def normalize_workspace_path(
    workspace: str | Path | None,
    *,
    home: Path | None = None,
) -> str | None:
    """Normalize a workspace path without consulting the process working directory."""
    if workspace is None:
        return None
    raw = str(workspace).strip()
    if not raw:
        return None
    if raw == "~":
        raw = str(home or Path.home())
    elif raw.startswith("~/"):
        raw = str((home or Path.home()) / raw[2:])
    normalized = os.path.normpath(raw.replace("\\", "/"))
    if normalized == ".":
        return None
    if len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    return normalized


def workspace_matches_root(workspace: str, root: str) -> bool:
    """Return True when normalized workspace equals root or lies strictly under root."""
    if root == "/":
        return workspace.startswith("/")
    return workspace == root or workspace.startswith(root + "/")


def normalize_server_url(server: str | None) -> str | None:
    """Normalize an Omnigent server identifier for server-scoped project identity."""
    if server is None:
        return None
    raw = str(server).strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        return urlunsplit(
            (parsed.scheme.lower(), parsed.netloc.lower(), path, "", "")
        )
    return raw.rstrip("/")


def omnigent_project_key(server: str, project_id: str) -> str:
    """Return an opaque, label-independent key for a server-scoped Omnigent project."""
    norm_server = normalize_server_url(server)
    clean_id = str(project_id).strip()
    if not norm_server or not clean_id:
        raise ValueError("server and project_id are required for an Omnigent project key")
    digest = hashlib.sha256(
        f"omnigent\0{norm_server}\0{clean_id}".encode("utf-8")
    ).hexdigest()[:12]
    return f"og-{digest}"


def workspace_project_key(normalized_workspace: str) -> str:
    """Return an opaque key for a distinct recorded workspace root."""
    digest = hashlib.sha256(
        f"workspace\0{normalized_workspace}".encode("utf-8")
    ).hexdigest()[:12]
    return f"ws-{digest}"


@dataclass(frozen=True, slots=True)
class ProjectInfo:
    project_key: str
    label: str
    topic_path: str | None = None
    omnigent_server: str | None = None
    omnigent_project_id: str | None = None
    workspaces: tuple[str, ...] = ()
    source: str = "derived"

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "label": self.label,
            "topic_path": self.topic_path,
            "omnigent_server": self.omnigent_server,
            "omnigent_project_id": self.omnigent_project_id,
            "workspaces": list(self.workspaces),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ProjectResolution:
    status: Literal["resolved", "ambiguous", "unfiled", "unknown"]
    project_key: str | None
    label: str | None
    reason: str
    ambiguous: bool = False
    candidates: tuple[ProjectInfo, ...] = ()
    topic_path: str | None = None
    omnigent_server: str | None = None
    omnigent_project_id: str | None = None
    workspaces: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.status == "resolved" and self.project_key is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "project_key": self.project_key,
            "label": self.label,
            "reason": self.reason,
            "ambiguous": self.ambiguous,
            "topic_path": self.topic_path,
            "omnigent_server": self.omnigent_server,
            "omnigent_project_id": self.omnigent_project_id,
            "workspaces": list(self.workspaces),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


@dataclass(frozen=True, slots=True)
class ProjectMembership:
    project_key: str
    page_ids: frozenset[str] = field(default_factory=frozenset)
    page_paths: frozenset[str] = field(default_factory=frozenset)
    session_ids: frozenset[str] = field(default_factory=frozenset)
    session_paths: frozenset[str] = field(default_factory=frozenset)


class AmbiguousProjectError(ValueError):
    """Raised when a project hint is ambiguous and requires explicit disambiguation."""

    def __init__(self, resolution: ProjectResolution) -> None:
        self.resolution = resolution
        candidate_desc = ", ".join(
            f"{c.project_key} ({c.label})" for c in resolution.candidates
        )
        detail = f" [{candidate_desc}]" if candidate_desc else ""
        super().__init__(
            f"ambiguous project ({resolution.reason}){detail}; select an explicit project key"
        )


def _is_postgres_conn(conn: Any) -> bool:
    return type(conn).__module__.startswith("psycopg")


def _table_exists(conn: Any, table: str) -> bool:
    if _is_postgres_conn(conn):
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (table,),
        ).fetchone()
        return row is not None
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _parse_json(value: Any) -> dict[str, Any]:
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


def _parse_tags(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except (ValueError, TypeError):
            return []
    return []


def _parse_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed if item is not None]
        except (ValueError, TypeError):
            return []
    return []


def _merge_project(
    existing: ProjectInfo | None,
    incoming: ProjectInfo,
) -> ProjectInfo:
    if existing is None:
        return incoming
    workspaces = tuple(dict.fromkeys((*existing.workspaces, *incoming.workspaces)))
    # Registered / config definitions take precedence over derived metadata.
    priority = {"registered": 3, "config": 2, "handoff": 1, "omnigent": 1, "topic": 1, "workspace": 0, "derived": 0}
    if priority.get(existing.source, 0) >= priority.get(incoming.source, 0):
        primary, secondary = existing, incoming
    else:
        primary, secondary = incoming, existing
    return ProjectInfo(
        project_key=primary.project_key,
        label=primary.label or secondary.label,
        topic_path=primary.topic_path or secondary.topic_path,
        omnigent_server=primary.omnigent_server or secondary.omnigent_server,
        omnigent_project_id=primary.omnigent_project_id or secondary.omnigent_project_id,
        workspaces=workspaces,
        source=primary.source,
    )


def register_project(
    store: Any,
    *,
    project_key: str,
    label: str,
    topic_path: str | None = None,
    omnigent_server: str | None = None,
    omnigent_project_id: str | None = None,
    workspace_root: str | Path | None = None,
    metadata: dict[str, Any] | None = None,
    home: Path | None = None,
) -> ProjectInfo:
    """Persist an explicit project registration in the local store."""
    key = validate_project_key(project_key)
    clean_label = str(label or "").strip()
    if not clean_label:
        raise ValueError("project label must be non-empty")
    if topic_path is not None:
        validate_page_path(topic_path)
    norm_server = normalize_server_url(omnigent_server)
    clean_og_id = str(omnigent_project_id).strip() if omnigent_project_id else None
    if bool(norm_server) != bool(clean_og_id):
        raise ValueError("omnigent_server and omnigent_project_id must be provided together")
    norm_ws = normalize_workspace_path(workspace_root, home=home)
    meta = dict(metadata or {})
    now = _now()
    if hasattr(store, "pages"):
        from psycopg.types.json import Jsonb

        with store.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO projects(project_key, label, topic_path, omnigent_server, "
                "omnigent_project_id, workspace_root, metadata, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (project_key) DO UPDATE SET "
                "label = excluded.label, topic_path = excluded.topic_path, "
                "omnigent_server = excluded.omnigent_server, "
                "omnigent_project_id = excluded.omnigent_project_id, "
                "workspace_root = excluded.workspace_root, "
                "metadata = excluded.metadata, updated_at = excluded.updated_at",
                (key, clean_label, topic_path, norm_server, clean_og_id, norm_ws, Jsonb(meta), now, now),
            )
    else:
        with store.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(project_key, label, topic_path, omnigent_server, "
                "omnigent_project_id, workspace_root, metadata, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_key) DO UPDATE SET "
                "label = excluded.label, topic_path = excluded.topic_path, "
                "omnigent_server = excluded.omnigent_server, "
                "omnigent_project_id = excluded.omnigent_project_id, "
                "workspace_root = excluded.workspace_root, "
                "metadata = excluded.metadata, updated_at = excluded.updated_at",
                (
                    key,
                    clean_label,
                    topic_path,
                    norm_server,
                    clean_og_id,
                    norm_ws,
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    now,
                    now,
                ),
            )
    return ProjectInfo(
        project_key=key,
        label=clean_label,
        topic_path=topic_path,
        omnigent_server=norm_server,
        omnigent_project_id=clean_og_id,
        workspaces=(norm_ws,) if norm_ws else (),
        source="registered",
    )


def sync_omnigent_project_names(
    store: Any,
    server: str,
    names: Mapping[str, str],
) -> int:
    """Store real Omnigent project names as labels; return how many rows were written.

    Rows use the same opaque key the resolver derives, so project keys never change. A project the
    user registered (or renamed) themselves, or one registered under another key, is left alone.
    """
    norm_server = normalize_server_url(server)
    if not norm_server:
        return 0
    with store.connection() as conn:
        existing = conn.execute(
            "SELECT project_key, label, omnigent_server, omnigent_project_id, metadata FROM projects"
        ).fetchall()
    by_id: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for key, label, row_server, row_id, raw_meta in existing:
        if row_id and normalize_server_url(row_server) == norm_server:
            by_id.setdefault(str(row_id), []).append((str(key), str(label), _parse_json(raw_meta)))

    written = 0
    for project_id, name in names.items():
        clean_id = str(project_id).strip()
        clean_name = str(name).strip()
        if not clean_id or not clean_name:
            continue
        og_key = omnigent_project_key(norm_server, clean_id)
        rows = by_id.get(clean_id, [])
        if any(
            key != og_key or meta.get("label_source") != OMNIGENT_LABEL_SOURCE for key, _l, meta in rows
        ):
            continue
        if any(label == clean_name for _k, label, _m in rows):
            continue
        register_project(
            store,
            project_key=og_key,
            label=clean_name,
            omnigent_server=norm_server,
            omnigent_project_id=clean_id,
            metadata={"label_source": OMNIGENT_LABEL_SOURCE},
        )
        written += 1
    return written


def move_session_project(
    store: Any,
    session_id: str,
    project_key: str | None,
    *,
    origin: str = "explicit",
    reason: str = "explicit_session_assignment",
) -> None:
    """Update a session's project association without touching raw event history."""
    validated_key = validate_project_key(project_key) if project_key is not None else None
    now = _now()
    if hasattr(store, "pages"):
        with store.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO session_projects(session_id, project_key, origin, reason, updated_at) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (session_id) DO UPDATE SET "
                "project_key = excluded.project_key, origin = excluded.origin, "
                "reason = excluded.reason, updated_at = excluded.updated_at",
                (session_id, validated_key, origin, reason, now),
            )
    else:
        with store.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO session_projects(session_id, project_key, origin, reason, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "project_key = excluded.project_key, origin = excluded.origin, "
                "reason = excluded.reason, updated_at = excluded.updated_at",
                (session_id, validated_key, origin, reason, now),
            )


@dataclass(slots=True)
class _ProjectCatalog:
    projects: dict[str, ProjectInfo]
    configured_workspaces: list[tuple[str, str]]  # (normalized_root, project_key), longest root first
    omnigent_map: dict[tuple[str, str], str]  # (norm_server, project_id) -> project_key
    topic_map: dict[str, str]  # topic_path -> project_key
    topic_pages: list[tuple[str, str]]  # active topics/* (path, title)
    recorded_workspaces: dict[str, str]  # normalized_workspace -> project_key
    colliding_basenames: set[str]
    generic: set[str]
    home: Path
    session_resolutions: dict[str, ProjectResolution]


def _match_configured_workspace(
    normalized_workspace: str,
    configured_workspaces: list[tuple[str, str]],
) -> str | None:
    for root, project_key in configured_workspaces:
        if workspace_matches_root(normalized_workspace, root):
            return project_key
    return None


def _unique_topic_for_basename(
    basename: str,
    topic_pages: list[tuple[str, str]],
    *,
    generic: set[str],
    colliding_basenames: set[str],
) -> tuple[str, str] | None:
    if not basename or basename in generic or basename in colliding_basenames:
        return None
    exact = [
        (path, title)
        for path, title in topic_pages
        if _normalize(path) == f"topics/{basename}"
    ]
    if len(exact) == 1:
        return exact[0]
    matches = [
        (path, title)
        for path, title in topic_pages
        if basename in _normalize(path) or basename in _normalize(title)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _topic_key(topic_path: str, existing_projects: dict[str, ProjectInfo]) -> str:
    slug = _normalize(Path(topic_path).name)
    if VALID_PROJECT_KEY_RE.fullmatch(slug):
        existing = existing_projects.get(slug)
        if existing is None or existing.topic_path in (None, topic_path):
            return slug
    digest = hashlib.sha256(f"topic\0{topic_path}".encode("utf-8")).hexdigest()[:12]
    return f"topic-{digest}"


def _build_catalog(
    conn: Any,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
) -> _ProjectCatalog:
    effective_home = home or Path.home()
    if config is None and generic is None:
        try:
            loaded = load_config(home=effective_home)
        except Exception:
            loaded = None
    else:
        loaded = config

    raw_generic = (
        generic
        if generic is not None
        else (
            loaded.curation_generic_workspaces
            if loaded is not None
            else (
                "code",
                "emails",
                "work",
                "projects",
                "repos",
                "src",
                "documents",
                "desktop",
                "downloads",
                "tmp",
            )
        )
    )
    normalized_generic = {_normalize(value) for value in raw_generic}

    projects: dict[str, ProjectInfo] = {}
    configured_ws_map: dict[str, str] = {}
    omnigent_map: dict[tuple[str, str], str] = {}
    topic_map: dict[str, str] = {}
    omnigent_names: dict[tuple[str, str], str] = {}

    # 1. Config project mappings
    if loaded is not None and getattr(loaded, "projects", None):
        for raw_key, entry in loaded.projects.items():
            key = validate_project_key(raw_key)
            workspaces: list[str] = []
            for ws in entry.get("workspaces") or ():
                norm_ws = normalize_workspace_path(ws, home=effective_home)
                if norm_ws:
                    workspaces.append(norm_ws)
                    configured_ws_map[norm_ws] = key
            norm_server = normalize_server_url(entry.get("omnigent_server"))
            og_id = str(entry.get("omnigent_project_id") or "").strip() or None
            if norm_server and og_id:
                omnigent_map[(norm_server, og_id)] = key
            topic_path = entry.get("topic_path")
            if topic_path:
                topic_map[topic_path] = key
            info = ProjectInfo(
                project_key=key,
                label=str(entry.get("label") or key),
                topic_path=topic_path,
                omnigent_server=norm_server,
                omnigent_project_id=og_id,
                workspaces=tuple(dict.fromkeys(workspaces)),
                source="config",
            )
            projects[key] = _merge_project(projects.get(key), info)

    # 2. Registered DB projects
    if _table_exists(conn, "projects"):
        rows = conn.execute(
            "SELECT project_key, label, topic_path, omnigent_server, "
            "omnigent_project_id, workspace_root, metadata FROM projects ORDER BY project_key"
        ).fetchall()
        for row in rows:
            key = validate_project_key(str(row[0]))
            meta = _parse_json(row[6])
            if meta.get("label_source") == OMNIGENT_LABEL_SOURCE:
                # Name synced from the Omnigent server: only labels sessions that reference the
                # project, so it neither adds empty projects nor displaces a user mapping.
                stored_server = normalize_server_url(row[3])
                if stored_server and row[4]:
                    omnigent_names[(stored_server, str(row[4]).strip())] = str(row[1])
                continue
            workspaces = []
            norm_root = normalize_workspace_path(row[5], home=effective_home)
            if norm_root:
                workspaces.append(norm_root)
                configured_ws_map[norm_root] = key
            for extra_ws in _parse_str_list(meta.get("workspaces")):
                norm_extra = normalize_workspace_path(extra_ws, home=effective_home)
                if norm_extra:
                    workspaces.append(norm_extra)
                    configured_ws_map[norm_extra] = key
            norm_server = normalize_server_url(row[3])
            og_id = str(row[4]).strip() if row[4] else None
            if norm_server and og_id:
                omnigent_map[(norm_server, og_id)] = key
            topic_path = str(row[2]) if row[2] else None
            if topic_path:
                topic_map[topic_path] = key
            info = ProjectInfo(
                project_key=key,
                label=str(row[1]),
                topic_path=topic_path,
                omnigent_server=norm_server,
                omnigent_project_id=og_id,
                workspaces=tuple(dict.fromkeys(workspaces)),
                source="registered",
            )
            projects[key] = _merge_project(projects.get(key), info)

    # 3. Active pages (projects/<key>/* and topics/*)
    topic_pages: list[tuple[str, str]] = []
    topic_titles: dict[str, str] = {}
    if _table_exists(conn, "pages"):
        page_rows = conn.execute(
            "SELECT p.path, v.title, v.content FROM pages p "
            "JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' ORDER BY p.path"
        ).fetchall()
        for row in page_rows:
            path = str(row[0])
            title = str(row[1] or "")
            if path.startswith("topics/"):
                topic_pages.append((path, title))
                topic_titles[path] = title
            elif path.startswith("projects/"):
                parts = path.split("/")
                if len(parts) >= 2 and VALID_PROJECT_KEY_RE.fullmatch(parts[1]):
                    pkey = parts[1]
                    content = _parse_json(row[2])
                    label = str(content.get("project_label") or "").strip() or (
                        title if len(parts) == 2 else pkey
                    )
                    info = ProjectInfo(
                        project_key=pkey,
                        label=label,
                        source="handoff",
                    )
                    projects[pkey] = _merge_project(projects.get(pkey), info)

    # Longest configured root wins for nested workspaces.
    configured_workspaces = sorted(
        configured_ws_map.items(),
        key=lambda item: (-len(item[0]), item[0]),
    )

    # 4. Sessions + session_projects + session_topics
    has_sp = _table_exists(conn, "session_projects")
    has_st = _table_exists(conn, "session_topics")
    session_rows: list[tuple[Any, ...]] = []
    if _table_exists(conn, "sessions"):
        sp_select = "sp.project_key, sp.origin, sp.reason" if has_sp else "NULL, NULL, NULL"
        sp_join = "LEFT JOIN session_projects sp ON sp.session_id = s.session_id" if has_sp else ""
        st_select = "st.session_id, st.page_path" if has_st else "NULL, NULL"
        st_join = "LEFT JOIN session_topics st ON st.session_id = s.session_id" if has_st else ""
        session_rows = conn.execute(
            f"SELECT s.session_id, s.workspace, s.metadata, {sp_select}, {st_select} "
            f"FROM sessions s {sp_join} {st_join} ORDER BY s.session_id"
        ).fetchall()

    # Pass 4a: collect distinct normalized non-generic workspaces to detect basename collisions.
    workspaces_by_basename: dict[str, set[str]] = {}
    for row in session_rows:
        norm_ws = normalize_workspace_path(row[1], home=effective_home)
        if not norm_ws:
            continue
        if _unrouted_workspace(norm_ws, generic=normalized_generic, home=effective_home):
            continue
        basename = _normalized_name(norm_ws)
        workspaces_by_basename.setdefault(basename, set()).add(norm_ws)
    for root, _pkey in configured_workspaces:
        basename = _normalized_name(root)
        workspaces_by_basename.setdefault(basename, set()).add(root)
    colliding_basenames = {
        basename for basename, paths in workspaces_by_basename.items() if len(paths) > 1
    }

    # Pass 4b: resolve each session and register derived projects.
    recorded_workspaces: dict[str, str] = {}
    session_resolutions: dict[str, ProjectResolution] = {}
    for row in session_rows:
        session_id = str(row[0])
        norm_ws = normalize_workspace_path(row[1], home=effective_home)
        meta = _parse_json(row[2])
        sp_key = str(row[3]) if row[3] is not None else None
        sp_origin = str(row[4]) if row[4] is not None else None
        st_has_row = row[6] is not None
        st_page_path = str(row[7]) if row[7] is not None else None

        # Priority 1: explicit session assignment
        if sp_origin == "explicit":
            if sp_key is None:
                session_resolutions[session_id] = ProjectResolution(
                    status="unfiled",
                    project_key=None,
                    label=None,
                    reason="explicitly_unfiled",
                )
            else:
                info = projects.get(sp_key) or ProjectInfo(
                    project_key=sp_key, label=sp_key, source="derived"
                )
                projects[sp_key] = info
                session_resolutions[session_id] = ProjectResolution(
                    status="resolved",
                    project_key=info.project_key,
                    label=info.label,
                    reason="explicit_session_assignment",
                    topic_path=info.topic_path,
                    omnigent_server=info.omnigent_server,
                    omnigent_project_id=info.omnigent_project_id,
                    workspaces=info.workspaces,
                )
            continue

        # Check Omnigent server-scoped project ID
        raw_og_id = str(meta.get("omnigent_project_id") or "").strip() or None
        norm_server = normalize_server_url(meta.get("omnigent_server"))
        og_name = str(meta.get("omnigent_project_name") or "").strip() or None

        ws_configured_key = (
            _match_configured_workspace(norm_ws, configured_workspaces) if norm_ws else None
        )

        if raw_og_id is not None:
            if not norm_server:
                session_resolutions[session_id] = ProjectResolution(
                    status="ambiguous",
                    project_key=None,
                    label=None,
                    reason="missing_omnigent_server",
                    ambiguous=True,
                )
                continue
            og_key = omnigent_map.get((norm_server, raw_og_id)) or omnigent_project_key(
                norm_server, raw_og_id
            )
            omnigent_map[(norm_server, raw_og_id)] = og_key
            og_info = ProjectInfo(
                project_key=og_key,
                label=(
                    omnigent_names.get((norm_server, raw_og_id))
                    or og_name
                    or f"Omnigent project {raw_og_id[:8]}"
                ),
                omnigent_server=norm_server,
                omnigent_project_id=raw_og_id,
                source="omnigent",
            )
            projects[og_key] = _merge_project(projects.get(og_key), og_info)
            if ws_configured_key is not None and ws_configured_key != og_key:
                session_resolutions[session_id] = ProjectResolution(
                    status="ambiguous",
                    project_key=None,
                    label=None,
                    reason="conflicting_hints",
                    ambiguous=True,
                    candidates=(projects[og_key], projects[ws_configured_key]),
                )
                continue
            resolved_info = projects[og_key]
            session_resolutions[session_id] = ProjectResolution(
                status="resolved",
                project_key=resolved_info.project_key,
                label=resolved_info.label,
                reason="omnigent_project_id",
                topic_path=resolved_info.topic_path,
                omnigent_server=resolved_info.omnigent_server,
                omnigent_project_id=resolved_info.omnigent_project_id,
                workspaces=resolved_info.workspaces,
            )
            continue

        # Priority 3: exact configured repository / workspace mapping
        if ws_configured_key is not None:
            resolved_info = projects[ws_configured_key]
            if norm_ws:
                recorded_workspaces[norm_ws] = ws_configured_key
            session_resolutions[session_id] = ProjectResolution(
                status="resolved",
                project_key=resolved_info.project_key,
                label=resolved_info.label,
                reason="configured_workspace",
                topic_path=resolved_info.topic_path,
                omnigent_server=resolved_info.omnigent_server,
                omnigent_project_id=resolved_info.omnigent_project_id,
                workspaces=resolved_info.workspaces,
            )
            continue

        # Priority 4a: explicit session_topics route
        if st_has_row:
            if st_page_path is None:
                session_resolutions[session_id] = ProjectResolution(
                    status="unfiled",
                    project_key=None,
                    label=None,
                    reason="explicitly_unrouted",
                )
                continue
            tkey = topic_map.get(st_page_path) or _topic_key(st_page_path, projects)
            topic_map[st_page_path] = tkey
            tlabel = topic_titles.get(st_page_path) or Path(st_page_path).name
            tinfo = ProjectInfo(
                project_key=tkey,
                label=tlabel,
                topic_path=st_page_path,
                source="topic",
            )
            projects[tkey] = _merge_project(projects.get(tkey), tinfo)
            resolved_info = projects[tkey]
            session_resolutions[session_id] = ProjectResolution(
                status="resolved",
                project_key=resolved_info.project_key,
                label=resolved_info.label,
                reason="topic_route",
                topic_path=resolved_info.topic_path,
                omnigent_server=resolved_info.omnigent_server,
                omnigent_project_id=resolved_info.omnigent_project_id,
                workspaces=resolved_info.workspaces,
            )
            continue

        # Priority 4b/5: recorded workspace
        if not norm_ws:
            session_resolutions[session_id] = ProjectResolution(
                status="unfiled",
                project_key=None,
                label=None,
                reason="missing_project_metadata",
            )
            continue

        if _unrouted_workspace(norm_ws, generic=normalized_generic, home=effective_home):
            session_resolutions[session_id] = ProjectResolution(
                status="unfiled",
                project_key=None,
                label=None,
                reason="generic_workspace",
            )
            continue

        basename = _normalized_name(norm_ws)
        unique_topic = _unique_topic_for_basename(
            basename,
            topic_pages,
            generic=normalized_generic,
            colliding_basenames=colliding_basenames,
        )
        if unique_topic is not None:
            tpath, ttitle = unique_topic
            tkey = topic_map.get(tpath) or _topic_key(tpath, projects)
            topic_map[tpath] = tkey
            tinfo = ProjectInfo(
                project_key=tkey,
                label=ttitle or Path(tpath).name,
                topic_path=tpath,
                workspaces=(norm_ws,),
                source="topic",
            )
            projects[tkey] = _merge_project(projects.get(tkey), tinfo)
            recorded_workspaces[norm_ws] = tkey
            resolved_info = projects[tkey]
            session_resolutions[session_id] = ProjectResolution(
                status="resolved",
                project_key=resolved_info.project_key,
                label=resolved_info.label,
                reason="unique_topic_route",
                topic_path=resolved_info.topic_path,
                omnigent_server=resolved_info.omnigent_server,
                omnigent_project_id=resolved_info.omnigent_project_id,
                workspaces=resolved_info.workspaces,
            )
            continue

        ws_key = workspace_project_key(norm_ws)
        ws_label = Path(norm_ws).name or norm_ws
        ws_info = ProjectInfo(
            project_key=ws_key,
            label=ws_label,
            workspaces=(norm_ws,),
            source="workspace",
        )
        projects[ws_key] = _merge_project(projects.get(ws_key), ws_info)
        recorded_workspaces[norm_ws] = ws_key
        resolved_info = projects[ws_key]
        session_resolutions[session_id] = ProjectResolution(
            status="resolved",
            project_key=resolved_info.project_key,
            label=resolved_info.label,
            reason="workspace_path",
            topic_path=resolved_info.topic_path,
            omnigent_server=resolved_info.omnigent_server,
            omnigent_project_id=resolved_info.omnigent_project_id,
            workspaces=resolved_info.workspaces,
        )

    # Also index any standalone topic pages not yet in projects if uniquely routed.
    for tpath, ttitle in topic_pages:
        if tpath in topic_map:
            continue
        slug = _normalize(Path(tpath).name)
        if slug in normalized_generic or slug in colliding_basenames:
            continue
        if VALID_PROJECT_KEY_RE.fullmatch(slug) and slug not in projects:
            topic_map[tpath] = slug
            projects[slug] = ProjectInfo(
                project_key=slug,
                label=ttitle or slug,
                topic_path=tpath,
                source="topic",
            )

    return _ProjectCatalog(
        projects=projects,
        configured_workspaces=configured_workspaces,
        omnigent_map=omnigent_map,
        topic_map=topic_map,
        topic_pages=topic_pages,
        recorded_workspaces=recorded_workspaces,
        colliding_basenames=colliding_basenames,
        generic=normalized_generic,
        home=effective_home,
        session_resolutions=session_resolutions,
    )


def _resolved_from_info(info: ProjectInfo, *, reason: str) -> ProjectResolution:
    return ProjectResolution(
        status="resolved",
        project_key=info.project_key,
        label=info.label,
        reason=reason,
        ambiguous=False,
        topic_path=info.topic_path,
        omnigent_server=info.omnigent_server,
        omnigent_project_id=info.omnigent_project_id,
        workspaces=info.workspaces,
    )


def resolve_project(
    conn: Any,
    *,
    project: str | None = None,
    omnigent_server: str | None = None,
    omnigent_project_id: str | None = None,
    workspace: str | Path | None = None,
    topic_path: str | None = None,
    session_id: str | None = None,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
) -> ProjectResolution:
    """Resolve a project deterministically without ever consulting os.getcwd()."""
    catalog = _build_catalog(conn, config=config, generic=generic, home=home)

    if session_id is not None and not any(
        hint is not None
        for hint in (project, omnigent_server, omnigent_project_id, workspace, topic_path)
    ):
        found = catalog.session_resolutions.get(str(session_id))
        if found is not None:
            return found
        return ProjectResolution(
            status="unknown",
            project_key=None,
            label=None,
            reason="unknown_session",
        )

    # Priority 1: explicit selection (disambiguates conflicting implicit hints).
    if project is not None:
        raw = str(project).strip()
        if not raw:
            return ProjectResolution(
                status="unknown",
                project_key=None,
                label=None,
                reason="missing_project_hint",
            )
        # 1a. Exact opaque project_key match (case-sensitive or lowercase exact key).
        if raw in catalog.projects:
            return _resolved_from_info(catalog.projects[raw], reason="explicit_key")
        if raw.startswith("projects/"):
            parts = raw.split("/")
            if len(parts) >= 2 and parts[1] in catalog.projects:
                return _resolved_from_info(catalog.projects[parts[1]], reason="explicit_key")
        # 1b. Exact topic_path match.
        if raw in catalog.topic_map:
            return _resolved_from_info(
                catalog.projects[catalog.topic_map[raw]],
                reason="explicit_topic",
            )
        # 1c. Match by display label (case-insensitive) — identical display names are ambiguous!
        folded = raw.casefold()
        label_matches = sorted(
            (
                info
                for info in catalog.projects.values()
                if info.label.casefold() == folded
            ),
            key=lambda item: item.project_key,
        )
        if len(label_matches) > 1:
            return ProjectResolution(
                status="ambiguous",
                project_key=None,
                label=None,
                reason="ambiguous_label",
                ambiguous=True,
                candidates=tuple(label_matches),
            )
        if len(label_matches) == 1:
            return _resolved_from_info(label_matches[0], reason="explicit_label")
        # 1d. Check if raw is a colliding workspace basename (e.g., "api" with two repos).
        norm_raw = _normalize(raw)
        if norm_raw in catalog.colliding_basenames:
            basename_matches = sorted(
                (
                    info
                    for info in catalog.projects.values()
                    if any(_normalized_name(ws) == norm_raw for ws in info.workspaces)
                    or info.label.casefold() == folded
                ),
                key=lambda item: item.project_key,
            )
            if len(basename_matches) > 1:
                return ProjectResolution(
                    status="ambiguous",
                    project_key=None,
                    label=None,
                    reason="ambiguous_label",
                    ambiguous=True,
                    candidates=tuple(basename_matches),
                )
        return ProjectResolution(
            status="unknown",
            project_key=None,
            label=None,
            reason="unknown_project",
        )

    # Implicit hints: collect every resolvable hint and detect conflicts!
    implicit_hits: list[tuple[str, ProjectInfo]] = []
    saw_hint = False

    # Priority 2: server-scoped Omnigent project ID
    if omnigent_project_id is not None or omnigent_server is not None:
        saw_hint = True
        clean_og_id = str(omnigent_project_id or "").strip() or None
        norm_server = normalize_server_url(omnigent_server)
        if clean_og_id and not norm_server:
            candidates = tuple(
                sorted(
                    (
                        info
                        for info in catalog.projects.values()
                        if info.omnigent_project_id == clean_og_id
                    ),
                    key=lambda item: item.project_key,
                )
            )
            return ProjectResolution(
                status="ambiguous",
                project_key=None,
                label=None,
                reason="missing_omnigent_server",
                ambiguous=True,
                candidates=candidates,
            )
        if norm_server and not clean_og_id:
            return ProjectResolution(
                status="ambiguous",
                project_key=None,
                label=None,
                reason="missing_omnigent_project_id",
                ambiguous=True,
            )
        if norm_server and clean_og_id:
            og_key = catalog.omnigent_map.get((norm_server, clean_og_id))
            if og_key is not None and og_key in catalog.projects:
                implicit_hits.append(("omnigent_project_id", catalog.projects[og_key]))
            else:
                return ProjectResolution(
                    status="unknown",
                    project_key=None,
                    label=None,
                    reason="unknown_omnigent_project",
                )

    # Priority 3: exact configured repository or workspace mapping (then recorded workspace)
    if workspace is not None:
        saw_hint = True
        norm_ws = normalize_workspace_path(workspace, home=catalog.home)
        if not norm_ws:
            return ProjectResolution(
                status="ambiguous",
                project_key=None,
                label=None,
                reason="missing_workspace",
                ambiguous=True,
            )
        cfg_key = _match_configured_workspace(norm_ws, catalog.configured_workspaces)
        if cfg_key is not None and cfg_key in catalog.projects:
            implicit_hits.append(("configured_workspace", catalog.projects[cfg_key]))
        elif _unrouted_workspace(norm_ws, generic=catalog.generic, home=catalog.home):
            if not implicit_hits:
                return ProjectResolution(
                    status="ambiguous",
                    project_key=None,
                    label=None,
                    reason="generic_workspace",
                    ambiguous=True,
                )
        else:
            rec_key = catalog.recorded_workspaces.get(norm_ws)
            if rec_key is None:
                # Check if workspace is strictly inside a recorded workspace root.
                for rec_ws, rkey in sorted(
                    catalog.recorded_workspaces.items(),
                    key=lambda item: (-len(item[0]), item[0]),
                ):
                    if workspace_matches_root(norm_ws, rec_ws):
                        rec_key = rkey
                        break
            if rec_key is not None and rec_key in catalog.projects:
                implicit_hits.append(("workspace_path", catalog.projects[rec_key]))
            else:
                basename = _normalized_name(norm_ws)
                unique_topic = _unique_topic_for_basename(
                    basename,
                    catalog.topic_pages,
                    generic=catalog.generic,
                    colliding_basenames=catalog.colliding_basenames,
                )
                if unique_topic is not None:
                    tpath = unique_topic[0]
                    tkey = catalog.topic_map.get(tpath)
                    if tkey and tkey in catalog.projects:
                        implicit_hits.append(("unique_topic_route", catalog.projects[tkey]))

    # Priority 4: unique existing topic route
    if topic_path is not None:
        saw_hint = True
        tkey = catalog.topic_map.get(topic_path)
        if tkey and tkey in catalog.projects:
            implicit_hits.append(("topic_route", catalog.projects[tkey]))
        elif not implicit_hits:
            return ProjectResolution(
                status="unknown",
                project_key=None,
                label=None,
                reason="unknown_topic",
            )

    if not saw_hint:
        return ProjectResolution(
            status="unknown",
            project_key=None,
            label=None,
            reason="missing_project_hint",
        )

    if not implicit_hits:
        return ProjectResolution(
            status="unknown",
            project_key=None,
            label=None,
            reason="unknown_project",
        )

    distinct_keys = list(dict.fromkeys(info.project_key for _reason, info in implicit_hits))
    if len(distinct_keys) > 1:
        candidates = tuple(
            sorted(
                (catalog.projects[k] for k in distinct_keys),
                key=lambda item: item.project_key,
            )
        )
        return ProjectResolution(
            status="ambiguous",
            project_key=None,
            label=None,
            reason="conflicting_hints",
            ambiguous=True,
            candidates=candidates,
        )

    winner_reason, winner_info = implicit_hits[0]
    return _resolved_from_info(winner_info, reason=winner_reason)


def build_project_catalog(
    conn: Any,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
) -> _ProjectCatalog:
    """Build the project catalog once so callers can pass it to several list/map helpers."""
    return _build_catalog(conn, config=config, generic=generic, home=home)


def list_projects(
    conn: Any,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
    catalog: _ProjectCatalog | None = None,
) -> list[ProjectInfo]:
    """Return all known projects sorted deterministically by project_key."""
    if catalog is None:
        catalog = _build_catalog(conn, config=config, generic=generic, home=home)
    return sorted(catalog.projects.values(), key=lambda item: item.project_key)


def session_project_map(
    conn: Any,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
    catalog: _ProjectCatalog | None = None,
) -> dict[str, ProjectResolution]:
    """Return the resolved project status for every stored session."""
    if catalog is None:
        catalog = _build_catalog(conn, config=config, generic=generic, home=home)
    return dict(catalog.session_resolutions)


def list_unfiled_sessions(
    conn: Any,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
    catalog: _ProjectCatalog | None = None,
) -> list[dict[str, Any]]:
    """Return unknown, unfiled, and ambiguous sessions so users can inspect or route them."""
    if catalog is None:
        catalog = _build_catalog(conn, config=config, generic=generic, home=home)
    if not _table_exists(conn, "sessions"):
        return []
    rows = conn.execute(
        "SELECT session_id, page_path, title, harness, workspace, "
        "COALESCE(source_updated_at, updated_at) AS activity_at, metadata "
        "FROM sessions ORDER BY COALESCE(source_updated_at, updated_at) DESC, session_id"
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row[0])
        res = catalog.session_resolutions.get(sid)
        if res is not None and res.resolved:
            continue
        meta = _parse_json(row[6])
        result.append(
            {
                "session_id": sid,
                "path": str(row[1]),
                "title": str(row[2]),
                "harness": str(meta.get("omnigent_harness") or row[3]),
                "source_harness": str(row[3]),
                "workspace": row[4],
                "activity_at": str(row[5]) if row[5] is not None else None,
                "status": res.status if res else "unfiled",
                "reason": res.reason if res else "missing_project_metadata",
                "candidates": [c.to_dict() for c in (res.candidates if res else ())],
            }
        )
    return result


def project_membership(
    conn: Any,
    project: str,
    *,
    config: WikiBricksConfig | None = None,
    generic: Iterable[str] | None = None,
    home: Path | None = None,
) -> ProjectMembership:
    """Compute exact page and session membership for a project without cross-project bleed."""
    catalog = _build_catalog(conn, config=config, generic=generic, home=home)
    resolution = resolve_project(
        conn,
        project=project,
        config=config,
        generic=generic,
        home=home,
    )
    if resolution.ambiguous:
        raise AmbiguousProjectError(resolution)
    if not resolution.resolved or resolution.project_key is None:
        return ProjectMembership(project_key=str(project).strip())

    key = resolution.project_key
    info = catalog.projects.get(key)
    topic_path = info.topic_path if info else None

    # Sessions belonging strictly to `key`
    session_ids: set[str] = set()
    session_paths: set[str] = set()
    session_to_key: dict[str, str] = {}
    session_path_to_key: dict[str, str] = {}
    if _table_exists(conn, "sessions"):
        for row in conn.execute("SELECT session_id, page_path FROM sessions").fetchall():
            sid = str(row[0])
            spath = str(row[1])
            sres = catalog.session_resolutions.get(sid)
            if sres and sres.resolved and sres.project_key:
                session_to_key[sid] = sres.project_key
                session_path_to_key[spath] = sres.project_key
                if sres.project_key == key:
                    session_ids.add(sid)
                    session_paths.add(spath)

    # Other projects' primary topic paths (to guarantee zero cross-project bleed)
    other_topic_paths = {
        other.topic_path
        for other_key, other in catalog.projects.items()
        if other_key != key and other.topic_path
    }

    page_ids: set[str] = set()
    page_paths: set[str] = set()
    if _table_exists(conn, "pages"):
        rows = conn.execute(
            "SELECT p.page_id, p.path, v.tags, v.content, v.source_ids "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active'"
        ).fetchall()
        project_prefix = f"projects/{key}/"
        project_tag = f"project:{key}"
        topic_prefix = f"{topic_path}/" if topic_path else None
        for row in rows:
            pid = str(row[0])
            path = str(row[1])
            if path.startswith("_meta/"):
                continue
            tags = _parse_tags(row[2])
            content = _parse_json(row[3])
            source_ids = _parse_str_list(row[4])

            # 1. Explicit project namespace
            if path.startswith(project_prefix):
                page_ids.add(pid)
                page_paths.add(path)
                continue
            # Never pull in another project's namespace
            if path.startswith("projects/"):
                continue
            # 2. Primary topic path or its subpages
            if topic_path and (path == topic_path or (topic_prefix and path.startswith(topic_prefix))):
                page_ids.add(pid)
                page_paths.add(path)
                continue
            # 3. Explicit project tag
            if project_tag in tags:
                page_ids.add(pid)
                page_paths.add(path)
                continue
            # 4. Explicit content.project_key
            if content.get("project_key") == key:
                page_ids.add(pid)
                page_paths.add(path)
                continue
            # Exclude pages explicitly belonging to another project
            if path in other_topic_paths:
                continue
            if any(tag.startswith("project:") and tag != project_tag for tag in tags):
                continue
            if content.get("project_key") and content.get("project_key") != key:
                continue
            # 5. Pages whose recorded source_ids link solely to sessions in this project
            if source_ids:
                referenced_keys: set[str] = set()
                for src in source_ids:
                    if src.startswith("session:"):
                        sid = src[len("session:") :]
                        if sid in session_to_key:
                            referenced_keys.add(session_to_key[sid])
                    elif src in session_path_to_key:
                        referenced_keys.add(session_path_to_key[src])
                if referenced_keys == {key}:
                    page_ids.add(pid)
                    page_paths.add(path)

    return ProjectMembership(
        project_key=key,
        page_ids=frozenset(page_ids),
        page_paths=frozenset(page_paths),
        session_ids=frozenset(session_ids),
        session_paths=frozenset(session_paths),
    )


__all__ = [
    "AmbiguousProjectError",
    "ProjectInfo",
    "ProjectMembership",
    "ProjectResolution",
    "VALID_PROJECT_KEY_RE",
    "list_projects",
    "list_unfiled_sessions",
    "move_session_project",
    "normalize_server_url",
    "normalize_workspace_path",
    "omnigent_project_key",
    "project_membership",
    "register_project",
    "resolve_project",
    "session_project_map",
    "validate_project_key",
    "workspace_matches_root",
    "workspace_project_key",
]
