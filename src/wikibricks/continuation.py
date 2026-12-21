"""Isolated Omnigent session continuation and reopen adapter with preview-first safety."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from wikibricks.continuity import build_resume_briefing
from wikibricks.projects import (
    normalize_server_url,
    normalize_workspace_path,
    project_membership,
    resolve_project,
    workspace_matches_root,
)

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_VERSION_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)(?:[^\s]*)?")
_MINIMUM_OMNIGENT_VERSION = (0, 11, 0)

_KNOWN_OMNIGENT_AGENTS = frozenset(
    {
        "claude",
        "claude-native",
        "codex",
        "codex-native",
        "cursor-native",
        "debby",
        "goose",
        "goose-native",
        "hermes",
        "hermes-native",
        "kimi",
        "kimi-native",
        "kiro",
        "kiro-native",
        "opencode",
        "opencode-native",
        "pi",
        "pi-native",
        "polly",
        "qwen",
        "qwen-native",
    }
)
_STANDALONE_ONLY_CLIENTS = frozenset({"cursor"})
_HISTORY_ONLY_SOURCES = frozenset({"history", "transcript", "archive", "meeting_notes", "local_chat_db"})
_UNCERTAIN_ERROR_TOKENS = ("timed out", "timeout", "connection reset", "broken pipe", "502", "503", "504")


@dataclass(frozen=True)
class OmnigentCapabilities:
    available: bool
    reason: str | None = None
    binary: str | None = None
    version: str | None = None
    supports_session_create: bool = False
    supports_message_stdin: bool = False
    supports_project_id: bool = False
    workspace_flag: str | None = None
    supports_create_server_flag: bool = False
    supports_resume: bool = False
    supports_resume_server_flag: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "version": self.version,
            "supports_session_create": self.supports_session_create,
            "supports_message_stdin": self.supports_message_stdin,
            "supports_project_id": self.supports_project_id,
            "workspace_flag": self.workspace_flag,
            "supports_resume": self.supports_resume,
        }


def load_omnigent_config(home: Path | None = None) -> tuple[dict[str, Any], str | None]:
    """Read ~/.omnigent/config.yaml safely without mutating anything."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    config_path = resolved_home / ".omnigent" / "config.yaml"
    if not config_path.exists():
        return {}, None
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}, "invalid_omnigent_config"
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return {}, "invalid_omnigent_config"
    return raw, None


def _configured_agents(omnigent_config: Mapping[str, Any]) -> set[str]:
    agents = set(_KNOWN_OMNIGENT_AGENTS)
    harnesses = omnigent_config.get("harness")
    if isinstance(harnesses, Mapping):
        for key in harnesses:
            if isinstance(key, str) and key != "default" and _SAFE_TOKEN_RE.match(key):
                agents.add(key)
    configured = omnigent_config.get("agents")
    if isinstance(configured, Mapping):
        for key in configured:
            if isinstance(key, str) and _SAFE_TOKEN_RE.match(key):
                agents.add(key)
    elif isinstance(configured, list):
        for item in configured:
            if isinstance(item, str) and _SAFE_TOKEN_RE.match(item):
                agents.add(item)
    return agents


def probe_omnigent_capabilities(
    *,
    command: str = "omnigent",
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
    offline: bool = False,
    timeout_seconds: int = 10,
) -> OmnigentCapabilities:
    """Inspect installed Omnigent CLI capabilities offline via --version and --help."""
    if offline:
        return OmnigentCapabilities(available=False, reason="offline")
    which_fn = which or shutil.which
    run_fn = run or subprocess.run
    binary = which_fn(command)
    if not binary:
        return OmnigentCapabilities(available=False, reason="omnigent_missing")

    try:
        ver_proc = run_fn(
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except (FileNotFoundError, OSError):
        return OmnigentCapabilities(available=False, reason="omnigent_missing")
    except subprocess.TimeoutExpired:
        return OmnigentCapabilities(available=False, reason="omnigent_probe_timeout")

    if ver_proc.returncode != 0:
        return OmnigentCapabilities(available=False, reason="omnigent_unusable")
    ver_match = _VERSION_RE.search(f"{ver_proc.stdout or ''}\n{ver_proc.stderr or ''}")
    if ver_match is None:
        return OmnigentCapabilities(available=False, reason="omnigent_version_unknown")
    parsed_ver = tuple(int(part) for part in ver_match.groups())
    if parsed_ver < _MINIMUM_OMNIGENT_VERSION:
        return OmnigentCapabilities(
            available=False,
            reason="omnigent_version_unsupported",
            binary=binary,
            version=ver_match.group(0),
        )

    create_text = ""
    create_ok = False
    try:
        create_proc = run_fn(
            [binary, "session", "create", "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
        create_ok = create_proc.returncode == 0
        create_text = f"{create_proc.stdout or ''}\n{create_proc.stderr or ''}"
    except (OSError, subprocess.TimeoutExpired):
        create_ok = False

    resume_text = ""
    resume_ok = False
    try:
        resume_proc = run_fn(
            [binary, "resume", "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
        resume_ok = resume_proc.returncode == 0
        resume_text = f"{resume_proc.stdout or ''}\n{resume_proc.stderr or ''}"
    except (OSError, subprocess.TimeoutExpired):
        resume_ok = False

    workspace_flag: str | None = None
    if "--workspace" in create_text:
        workspace_flag = "--workspace"
    elif "--cwd" in create_text:
        workspace_flag = "--cwd"

    return OmnigentCapabilities(
        available=True,
        binary=binary,
        version=ver_match.group(0),
        supports_session_create=create_ok and "--agent" in create_text,
        supports_message_stdin=create_ok and "--message-file" in create_text,
        supports_project_id=create_ok and "--project-id" in create_text,
        workspace_flag=workspace_flag,
        supports_create_server_flag=create_ok and "--server" in create_text,
        supports_resume=resume_ok,
        supports_resume_server_flag=resume_ok and "--server" in resume_text,
    )


def safe_cli_command(
    *,
    project_key: str,
    continue_with: str | None = None,
    reopen_session_id: str | None = None,
    confirm: bool = True,
) -> str | None:
    """Build a safe copyable WikiBricks CLI command without embedding prompts or secrets."""
    if not _SAFE_TOKEN_RE.match(project_key):
        return None
    parts = ["wikibricks", "resume", "--project", shlex.quote(project_key)]
    if continue_with is not None:
        if not _SAFE_TOKEN_RE.match(continue_with):
            return None
        parts.extend(["--continue-with", shlex.quote(continue_with)])
    elif reopen_session_id is not None:
        if not _SAFE_TOKEN_RE.match(reopen_session_id):
            return None
        parts.extend(["--reopen", shlex.quote(reopen_session_id)])
    if confirm:
        parts.append("--confirm")
    return " ".join(parts)


def _format_command_preview(argv: list[str] | None, *, pipes_brief: bool) -> str | None:
    if not argv:
        return None
    rendered = " ".join(shlex.quote(part) for part in argv)
    return f"{rendered}  # brief piped via stdin" if pipes_brief else rendered


def _resolve_target_server(
    *,
    project_server: str | None,
    explicit_server: str | None,
    configured_server: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Validate server consistency without ever silently falling back to another server.

    Returns (resolved_server, error_reason, detail_message).
    """
    norm_project = normalize_server_url(project_server)
    norm_explicit = normalize_server_url(explicit_server)
    norm_configured = normalize_server_url(configured_server)

    if explicit_server and norm_explicit is None:
        return None, "invalid_server", "Explicit --server URL is invalid."

    if norm_explicit and norm_project and norm_explicit != norm_project:
        return (
            None,
            "server_mismatch",
            f"Explicit server ({norm_explicit}) does not match project server ({norm_project}).",
        )
    if norm_project and norm_configured and norm_project != norm_configured:
        return (
            None,
            "server_mismatch",
            f"Project server ({norm_project}) differs from configured Omnigent server ({norm_configured}). "
            "Switch ~/.omnigent/config.yaml server explicitly rather than falling back.",
        )
    if norm_explicit and norm_configured and norm_explicit != norm_configured:
        return (
            None,
            "server_mismatch",
            f"Requested server ({norm_explicit}) differs from configured Omnigent server ({norm_configured}).",
        )

    resolved = norm_project or norm_explicit or norm_configured
    if resolved is None:
        return None, "missing_server", "No Omnigent server is configured for this destination."
    return resolved, None, None


def _resolve_in_store(store: Any, *, project: str):
    if hasattr(store, "store"):
        store = store.store
    with store.connection() as conn:
        return resolve_project(conn, project=project)


def _membership_in_store(store: Any, project_key: str):
    if hasattr(store, "store"):
        store = store.store
    with store.connection() as conn:
        return project_membership(conn, project_key)


def preview_continue_with(
    store: Any,
    *,
    project: str,
    agent: str,
    query: str | None = None,
    workspace: str | None = None,
    server: str | None = None,
    home: Path | None = None,
    offline: bool = False,
    command: str = "omnigent",
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Preview starting a new Omnigent conversation in another harness with a scoped brief."""
    briefing = build_resume_briefing(store, project=project, query=query)
    resolution = _resolve_in_store(store, project=project)
    brief_text = briefing["briefing"]

    if briefing["status"] == "ambiguous" or resolution.status != "resolved" or resolution.project_key is None:
        return {
            "action": "continue_with",
            "status": "ambiguous",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": resolution.reason or "ambiguous_project",
            "message": "Project could not be resolved unambiguously; choose an explicit project key.",
            "project_key": None,
            "project_label": None,
            "target_agent": agent,
            "target_server": None,
            "target_workspace": None,
            "omnigent_project_id": None,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    project_key = resolution.project_key
    project_label = resolution.label
    project_workspaces = list(resolution.workspaces)
    omnigent_project_id = resolution.omnigent_project_id
    project_server = resolution.omnigent_server
    cli_cmd = safe_cli_command(project_key=project_key, continue_with=agent, confirm=True)

    clean_agent = (agent or "").strip()
    if not clean_agent or not _SAFE_TOKEN_RE.match(clean_agent):
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "invalid_agent",
            "message": "Target agent name is invalid; copy the briefing manually.",
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server,
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    if clean_agent in _STANDALONE_ONLY_CLIENTS:
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "standalone_client",
            "message": (
                "Standalone Cursor connects via local MCP (wiki_search mode='resume') rather than "
                "Omnigent session create. Use --continue-with cursor-native for Omnigent, or copy the brief."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server,
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    omnigent_config, cfg_error = load_omnigent_config(home=home)
    configured_server = (
        omnigent_config.get("server")
        if isinstance(omnigent_config.get("server"), str)
        else None
    )
    allowed_agents = _configured_agents(omnigent_config)
    if clean_agent not in allowed_agents:
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "unsupported_runtime",
            "message": (
                f"Runtime {clean_agent!r} is not a recognized or configured Omnigent agent. "
                "Use the copyable brief instead."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server or normalize_server_url(configured_server),
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    caps = probe_omnigent_capabilities(
        command=command,
        which=which,
        run=run,
        offline=offline,
    )
    if not caps.available or not (caps.supports_session_create and caps.supports_message_stdin):
        reason = caps.reason or "session_create_unsupported"
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": reason,
            "message": (
                f"Native Omnigent session creation is unavailable ({reason}); "
                "copy the scoped brief into your target harness."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server or normalize_server_url(configured_server),
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": caps.to_dict(),
        }

    if cfg_error:
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": cfg_error,
            "message": "Omnigent configuration (~/.omnigent/config.yaml) could not be read; copy the brief instead.",
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server,
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": caps.to_dict(),
        }

    resolved_server, server_err, server_msg = _resolve_target_server(
        project_server=project_server,
        explicit_server=server,
        configured_server=configured_server,
    )
    if server_err is not None:
        return {
            "action": "continue_with",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": server_err,
            "message": server_msg or "Omnigent server mismatch; copy the brief instead.",
            "project_key": project_key,
            "project_label": project_label,
            "target_agent": clean_agent,
            "target_server": project_server or normalize_server_url(configured_server),
            "target_workspace": project_workspaces[0] if project_workspaces else None,
            "omnigent_project_id": omnigent_project_id,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": caps.to_dict(),
        }

    binary = caps.binary or command
    target_workspace = project_workspaces[0] if project_workspaces else None
    argv: list[str]

    if omnigent_project_id and project_server:
        if not caps.supports_project_id:
            return {
                "action": "continue_with",
                "status": "copy_brief",
                "can_launch": False,
                "fallback_mode": "copy_brief",
                "reason": "project_id_flag_unsupported",
                "message": "Installed Omnigent CLI does not support --project-id; copy the brief instead.",
                "project_key": project_key,
                "project_label": project_label,
                "target_agent": clean_agent,
                "target_server": resolved_server,
                "target_workspace": target_workspace,
                "omnigent_project_id": omnigent_project_id,
                "command": None,
                "command_preview": None,
                "pipes_brief": False,
                "cli_command": cli_cmd,
                "briefing": briefing,
                "copyable_brief": brief_text,
                "capabilities": caps.to_dict(),
            }
        argv = [
            binary,
            "session",
            "create",
            "--agent",
            clean_agent,
            "--project-id",
            omnigent_project_id,
            "--message-file",
            "-",
        ]
        if not configured_server and resolved_server and caps.supports_create_server_flag:
            argv.extend(["--server", resolved_server])
    else:
        # Never substitute a WikiBricks project_key for an Omnigent --project-id.
        norm_explicit_ws = normalize_workspace_path(workspace) if workspace else None
        if not norm_explicit_ws:
            return {
                "action": "continue_with",
                "status": "copy_brief",
                "can_launch": False,
                "fallback_mode": "copy_brief",
                "reason": "missing_omnigent_project_id",
                "message": (
                    "This project has no recorded Omnigent project ID. Pass an explicit supported "
                    "--workspace PATH or copy the scoped brief manually."
                ),
                "project_key": project_key,
                "project_label": project_label,
                "target_agent": clean_agent,
                "target_server": resolved_server,
                "target_workspace": target_workspace,
                "omnigent_project_id": None,
                "command": None,
                "command_preview": None,
                "pipes_brief": False,
                "cli_command": cli_cmd,
                "briefing": briefing,
                "copyable_brief": brief_text,
                "capabilities": caps.to_dict(),
            }
        if project_workspaces and not any(
            workspace_matches_root(norm_explicit_ws, root) for root in project_workspaces
        ):
            return {
                "action": "continue_with",
                "status": "copy_brief",
                "can_launch": False,
                "fallback_mode": "copy_brief",
                "reason": "workspace_mismatch",
                "message": (
                    f"Explicit workspace {norm_explicit_ws} does not match project {project_key!r} workspaces."
                ),
                "project_key": project_key,
                "project_label": project_label,
                "target_agent": clean_agent,
                "target_server": resolved_server,
                "target_workspace": norm_explicit_ws,
                "omnigent_project_id": None,
                "command": None,
                "command_preview": None,
                "pipes_brief": False,
                "cli_command": cli_cmd,
                "briefing": briefing,
                "copyable_brief": brief_text,
                "capabilities": caps.to_dict(),
            }
        if not caps.workspace_flag:
            return {
                "action": "continue_with",
                "status": "copy_brief",
                "can_launch": False,
                "fallback_mode": "copy_brief",
                "reason": "workspace_flag_unsupported",
                "message": (
                    "Installed Omnigent CLI does not advertise workspace creation flags without "
                    "--project-id; copy the scoped brief manually."
                ),
                "project_key": project_key,
                "project_label": project_label,
                "target_agent": clean_agent,
                "target_server": resolved_server,
                "target_workspace": norm_explicit_ws,
                "omnigent_project_id": None,
                "command": None,
                "command_preview": None,
                "pipes_brief": False,
                "cli_command": cli_cmd,
                "briefing": briefing,
                "copyable_brief": brief_text,
                "capabilities": caps.to_dict(),
            }
        target_workspace = norm_explicit_ws
        argv = [
            binary,
            "session",
            "create",
            "--agent",
            clean_agent,
            caps.workspace_flag,
            norm_explicit_ws,
            "--message-file",
            "-",
        ]
        if not configured_server and resolved_server and caps.supports_create_server_flag:
            argv.extend(["--server", resolved_server])

    return {
        "action": "continue_with",
        "status": "ready",
        "can_launch": True,
        "fallback_mode": None,
        "reason": None,
        "message": (
            f"Ready to start a new {clean_agent} conversation on {resolved_server} "
            "with the scoped briefing piped via stdin."
        ),
        "project_key": project_key,
        "project_label": project_label,
        "target_agent": clean_agent,
        "target_server": resolved_server,
        "target_workspace": target_workspace,
        "omnigent_project_id": omnigent_project_id,
        "command": argv,
        "command_preview": _format_command_preview(argv, pipes_brief=True),
        "pipes_brief": True,
        "cli_command": cli_cmd,
        "briefing": briefing,
        "copyable_brief": brief_text,
        "capabilities": caps.to_dict(),
    }


def _find_session_row(store: Any, session_ref: str) -> dict[str, Any] | None:
    clean_ref = (session_ref or "").strip()
    if not clean_ref:
        return None
    if hasattr(store, "store"):
        store = store.store
    with store.connection() as conn:
        is_pg = type(conn).__module__.startswith("psycopg")
        if is_pg:
            row = conn.execute(
                "SELECT session_id::text, harness, external_id, workspace, metadata, updated_at, source_updated_at "
                "FROM sessions WHERE session_id::text = %s OR external_id = %s LIMIT 1",
                (clean_ref, clean_ref),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT session_id, harness, external_id, workspace, metadata, updated_at, source_updated_at "
                "FROM sessions WHERE session_id = ? OR external_id = ? LIMIT 1",
                (clean_ref, clean_ref),
            ).fetchone()
    if row is None:
        return None
    raw_meta = row[4]
    if isinstance(raw_meta, str):
        meta = json.loads(raw_meta)
    elif isinstance(raw_meta, Mapping):
        meta = dict(raw_meta)
    else:
        meta = {}
    return {
        "session_id": str(row[0]),
        "harness": str(row[1]),
        "external_id": str(row[2] or ""),
        "workspace": str(row[3]) if row[3] else None,
        "metadata": meta,
        "updated_at": str(row[5]) if row[5] else None,
        "source_updated_at": str(row[6]) if row[6] else None,
    }


def preview_reopen_session(
    store: Any,
    *,
    project: str,
    session_id: str,
    query: str | None = None,
    server: str | None = None,
    home: Path | None = None,
    offline: bool = False,
    command: str = "omnigent",
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Preview natively reopening a compatible original Omnigent conversation."""
    briefing = build_resume_briefing(store, project=project, query=query)
    resolution = _resolve_in_store(store, project=project)
    brief_text = briefing["briefing"]

    if briefing["status"] == "ambiguous" or resolution.status != "resolved" or resolution.project_key is None:
        return {
            "action": "reopen",
            "status": "ambiguous",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": resolution.reason or "ambiguous_project",
            "message": "Project could not be resolved unambiguously; choose an explicit project key.",
            "project_key": None,
            "project_label": None,
            "session_id": session_id,
            "external_session_id": None,
            "original_harness": None,
            "target_server": None,
            "target_workspace": None,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    project_key = resolution.project_key
    project_label = resolution.label
    cli_cmd = safe_cli_command(project_key=project_key, reopen_session_id=session_id, confirm=True)

    session = _find_session_row(store, session_id)
    if session is None:
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "session_not_found",
            "message": f"Session {session_id!r} was not found in local memory; copy the brief instead.",
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session_id,
            "external_session_id": None,
            "original_harness": None,
            "target_server": resolution.omnigent_server,
            "target_workspace": resolution.workspaces[0] if resolution.workspaces else None,
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    membership = _membership_in_store(store, project_key)
    if session["session_id"] not in membership.session_ids:
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "cross_project_session",
            "message": (
                f"Session {session_id!r} does not belong to project {project_key!r}. "
                "Refusing cross-project reopen."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"] or None,
            "original_harness": None,
            "target_server": resolution.omnigent_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    meta = session["metadata"]
    original_runtime = str(meta.get("omnigent_harness") or session["harness"])
    session_server = normalize_server_url(
        meta.get("omnigent_server") if isinstance(meta.get("omnigent_server"), str) else None
    )

    if session["harness"] != "omnigent":
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "standalone_session",
            "message": (
                f"Session {session['session_id']} is from standalone harness {session['harness']!r}, "
                "not an Omnigent session. Copy the scoped brief or use --continue-with."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"] or None,
            "original_harness": original_runtime,
            "target_server": session_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    source_kind = str(meta.get("source") or meta.get("import_source") or "").strip().lower()
    is_history_only = (
        bool(meta.get("history_only"))
        or bool(meta.get("archived"))
        or meta.get("resumable") is False
        or source_kind in _HISTORY_ONLY_SOURCES
        or not session["external_id"]
        or not session_server
    )
    if is_history_only:
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": "history_only_import",
            "message": (
                "This session is a history-only or non-server import and cannot be reopened natively "
                "with omnigent resume. Start a new conversation with --continue-with or copy the brief."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"] or None,
            "original_harness": original_runtime,
            "target_server": session_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": None,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    omnigent_config, cfg_error = load_omnigent_config(home=home)
    configured_server = (
        omnigent_config.get("server")
        if isinstance(omnigent_config.get("server"), str)
        else None
    )
    if cfg_error:
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": cfg_error,
            "message": "Omnigent configuration (~/.omnigent/config.yaml) could not be read; copy the brief instead.",
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"],
            "original_harness": original_runtime,
            "target_server": session_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": None,
        }

    caps = probe_omnigent_capabilities(
        command=command,
        which=which,
        run=run,
        offline=offline,
    )
    if not caps.available or not caps.supports_resume:
        reason = caps.reason or "resume_unsupported"
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": reason,
            "message": (
                f"Native omnigent resume is unavailable ({reason}); "
                "copy the scoped brief or use --continue-with."
            ),
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"],
            "original_harness": original_runtime,
            "target_server": session_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": caps.to_dict(),
        }

    resolved_server, server_err, server_msg = _resolve_target_server(
        project_server=session_server,
        explicit_server=server,
        configured_server=configured_server,
    )
    if server_err is not None:
        return {
            "action": "reopen",
            "status": "copy_brief",
            "can_launch": False,
            "fallback_mode": "copy_brief",
            "reason": server_err,
            "message": server_msg or "Omnigent server mismatch; refusing native reopen.",
            "project_key": project_key,
            "project_label": project_label,
            "session_id": session["session_id"],
            "external_session_id": session["external_id"],
            "original_harness": original_runtime,
            "target_server": session_server,
            "target_workspace": session["workspace"],
            "command": None,
            "command_preview": None,
            "pipes_brief": False,
            "cli_command": cli_cmd,
            "briefing": briefing,
            "copyable_brief": brief_text,
            "capabilities": caps.to_dict(),
        }

    binary = caps.binary or command
    argv = [binary, "resume", session["external_id"]]
    if not configured_server and resolved_server and caps.supports_resume_server_flag:
        argv.extend(["--server", resolved_server])

    return {
        "action": "reopen",
        "status": "ready",
        "can_launch": True,
        "fallback_mode": None,
        "reason": None,
        "message": (
            f"Ready to reopen original Omnigent session {session['external_id']} "
            f"(runtime: {original_runtime}) on {resolved_server}. "
            "Native resume keeps the original runtime; use --continue-with to switch harnesses."
        ),
        "project_key": project_key,
        "project_label": project_label,
        "session_id": session["session_id"],
        "external_session_id": session["external_id"],
        "original_harness": original_runtime,
        "target_server": resolved_server,
        "target_workspace": session["workspace"],
        "command": argv,
        "command_preview": _format_command_preview(argv, pipes_brief=False),
        "pipes_brief": False,
        "cli_command": cli_cmd,
        "briefing": briefing,
        "copyable_brief": brief_text,
        "capabilities": caps.to_dict(),
    }


def render_continuation_preview(preview: Mapping[str, Any]) -> str:
    """Format a human-readable confirmation preview for CLI output."""
    lines: list[str] = []
    action = preview.get("action")
    if action == "continue_with":
        lines.append(
            f"Continuation Preview (new conversation with {preview.get('target_agent') or 'unknown'})"
        )
    else:
        lines.append(
            f"Reopen Preview (original session {preview.get('external_session_id') or preview.get('session_id')})"
        )

    lines.append(
        f"Project: {preview.get('project_label') or preview.get('project_key') or 'unresolved'} "
        f"({preview.get('project_key') or 'none'})"
    )
    lines.append(f"Target server: {preview.get('target_server') or 'none (local / standalone)'}")
    lines.append(f"Target workspace: {preview.get('target_workspace') or 'none'}")
    if action == "continue_with":
        lines.append(f"Target harness/agent: {preview.get('target_agent') or 'none'}")
        lines.append(f"Omnigent project ID: {preview.get('omnigent_project_id') or 'none'}")
    else:
        lines.append(f"Original runtime: {preview.get('original_harness') or 'unknown'}")

    if preview.get("can_launch"):
        lines.append(f"Command: {preview.get('command_preview')}")
    else:
        lines.append(f"Launch unavailable ({preview.get('reason')}): {preview.get('message')}")
        lines.append("Fallback: copy the scoped briefing below.")

    lines.append("")
    lines.append("--- Scoped Briefing ---")
    lines.append(str(preview.get("copyable_brief") or ""))
    lines.append("--- End Briefing ---")
    return "\n".join(lines)


def _sanitize_output(text: str | None, *, max_chars: int = 240) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def execute_continuation(
    preview: Mapping[str, Any],
    *,
    run: Callable[..., Any] | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Execute one already-previewed and confirmed Omnigent command without retries."""
    if not preview.get("can_launch") or not preview.get("command"):
        return {
            "status": "blocked",
            "launched": False,
            "reason": preview.get("reason") or "not_launchable",
            "message": str(preview.get("message") or "Launch is not available for this preview."),
            "copyable_brief": str(preview.get("copyable_brief") or ""),
        }

    run_fn = run or subprocess.run
    argv = [str(part) for part in preview["command"]]
    pipes_brief = bool(preview.get("pipes_brief"))
    stdin_payload = str(preview.get("copyable_brief") or "") if pipes_brief else None

    try:
        proc = run_fn(
            argv,
            input=stdin_payload,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return {
            "status": "failed",
            "launched": False,
            "reason": "command_missing",
            "message": "Omnigent executable was not found at launch time. Nothing was sent.",
            "copyable_brief": str(preview.get("copyable_brief") or ""),
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "uncertain",
            "launched": False,
            "reason": "launch_timeout",
            "message": (
                "Omnigent launch timed out before returning. The remote session may already have "
                "been created; check your Omnigent sessions before trying again (no automatic retry)."
            ),
            "copyable_brief": str(preview.get("copyable_brief") or ""),
        }
    except OSError:
        return {
            "status": "failed",
            "launched": False,
            "reason": "launch_os_error",
            "message": "Failed to start the Omnigent process. Copy the brief manually.",
            "copyable_brief": str(preview.get("copyable_brief") or ""),
        }

    stderr_summary = _sanitize_output(getattr(proc, "stderr", ""))
    stdout_summary = _sanitize_output(getattr(proc, "stdout", ""))
    if proc.returncode == 0:
        return {
            "status": "launched",
            "launched": True,
            "reason": None,
            "message": "Omnigent command completed successfully.",
            "output_summary": stdout_summary,
        }

    combined_lower = f"{stderr_summary} {stdout_summary}".lower()
    if preview.get("action") == "continue_with" and any(
        token in combined_lower for token in _UNCERTAIN_ERROR_TOKENS
    ):
        return {
            "status": "uncertain",
            "launched": False,
            "reason": "uncertain_remote_result",
            "message": (
                "Omnigent returned an uncertain network/timeout error while creating the session. "
                "Check existing Omnigent sessions before retrying (no automatic retry)."
            ),
            "detail": stderr_summary or stdout_summary,
            "copyable_brief": str(preview.get("copyable_brief") or ""),
        }

    return {
        "status": "failed",
        "launched": False,
        "reason": "command_failed",
        "message": f"Omnigent exited with status {proc.returncode}. No automatic retry was attempted.",
        "detail": stderr_summary or stdout_summary,
        "copyable_brief": str(preview.get("copyable_brief") or ""),
    }


def interactive_confirm(prompt: str = "Proceed with launch? [y/N]: ") -> bool:
    """Require an interactive terminal confirmation before launching any external session."""
    if not (os.isatty(0) if hasattr(os, "isatty") else False):
        return False
    try:
        answer = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() in {"y", "yes"}


__all__ = [
    "OmnigentCapabilities",
    "execute_continuation",
    "interactive_confirm",
    "load_omnigent_config",
    "preview_continue_with",
    "preview_reopen_session",
    "probe_omnigent_capabilities",
    "render_continuation_preview",
    "safe_cli_command",
]
