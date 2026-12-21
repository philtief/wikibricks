"""Harness-neutral stdio MCP server backed by local SQLite."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from importlib import metadata
from pathlib import Path
from typing import Any

from wikibricks.resources import get_server_instructions, get_tool_schemas

_LOGGER = logging.getLogger(__name__)
_TOOL_CACHE: dict[str, dict[str, Any]] = {}
_VERSION_RECHECK_SECONDS = 30
# started: version at process start; current/checked_at: the latest re-read.
_GUARD: dict[str, Any] = {}


def _monotonic() -> float:
    return time.monotonic()


def _installed_version() -> str | None:
    try:
        return metadata.version("wikibricks")
    except Exception:
        return None


def _start_version_guard() -> None:
    version = _installed_version()
    _GUARD.update(started=version, current=version, checked_at=_monotonic())


def _upgrade_message() -> str | None:
    """Return the restart notice once the installed version differs from the running one."""
    started = _GUARD.get("started")
    if started is None:
        return None
    now = _monotonic()
    if now - _GUARD["checked_at"] >= _VERSION_RECHECK_SECONDS:
        _GUARD["current"] = _installed_version()
        _GUARD["checked_at"] = now
    current = _GUARD["current"]
    if current is None or current == started:
        return None
    return (
        f"WikiBricks was upgraded from {started} to {current} while this MCP server was "
        "running. Restart it: reconnect the wikibricks MCP server (for example /mcp) "
        "or restart the client."
    )


_start_version_guard()


def _build_tools() -> dict[str, Any]:
    from wikibricks import WikiClient, make_agent_tools
    from wikibricks.client import resolve_database_target
    from wikibricks.storage.targets import is_postgres_target

    target = resolve_database_target()
    is_pg = is_postgres_target(target)
    cache_key = str(target) if is_pg else str(Path(target).expanduser().resolve())
    cached = _TOOL_CACHE.get(cache_key)
    if cached is not None and (is_pg or Path(cache_key).exists()):
        return cached

    client = WikiClient(target)
    write_tools = make_agent_tools(client=client)
    def wiki_index(prefix=None):
        from wikibricks.curation.backlog import load_curation_backlog
        from wikibricks.curation.repository import pending_review_runs
        from wikibricks.maintenance import capture_status

        pages = [
            page
            for page in client.list_pages(path_prefix=prefix)
            if page["page_type"] not in {"session", "archive"}
        ]
        with client.store.connection() as conn:
            status = capture_status(conn)
            backlog = load_curation_backlog(conn)
        if status["capture_stale"]:
            last = status["capture"]["last_session_at"] or "never"
            pages.append(
                {
                    "path": "_meta/capture-status",
                    "title": "Warning: WikiBricks is not recording new sessions",
                    "page_type": "warning",
                    "summary": (
                        f"The newest recorded session is from {last}. Tell the user that "
                        "memory capture has stopped and that `wikibricks check` shows details."
                    ),
                }
            )
        if backlog:
            pages.append(
                {
                    "path": "_meta/curation-backlog",
                    "title": "Curation backlog: projects with new sessions and no updated page",
                    "page_type": "backlog",
                    "summary": (
                        "Update or create the project's topics/ page with wiki_write_page "
                        "when the current task touches one of these projects."
                    ),
                    "items": backlog,
                }
            )
        pending_runs = pending_review_runs(client.store, migrate=False)
        if pending_runs:
            pending = sum(run["pending_patches"] for run in pending_runs)
            pages.append(
                {
                    "path": "_meta/curation-review",
                    "page_type": "review",
                    "title": f"Curation review: {pending} proposed changes wait for review",
                    "summary": (
                        f"Tell the user about these proposed changes. Inspect pending groups with "
                        f"`wikibricks sync plan {pending_runs[0]['run_id']}` and review one group at a time with "
                        f"`wikibricks sync review {pending_runs[0]['run_id']} <group_id>` or in /review."
                    ),
                    "items": pending_runs,
                }
            )
        return pages

    def wiki_search(
        query: str,
        k: int = 5,
        project: str | None = None,
        mode: str = "search",
    ):
        if mode == "search":
            return client.search(query, num_results=k, project=project)
        if mode == "resume":
            if not project or not str(project).strip():
                raise ValueError("project is required when mode='resume'")
            return client.resume(project=project, query=query or None)
        raise ValueError(f"unsupported wiki_search mode: {mode!r}; expected 'search' or 'resume'")

    tools = {
        "wiki_search": wiki_search,
        "wiki_read_full": client.read_page,
        "wiki_index": wiki_index,
        "wiki_write_page": write_tools["wiki_write_page"],
        "wiki_promote_answer": write_tools["wiki_promote_answer"],
    }
    _TOOL_CACHE[cache_key] = tools
    return tools


def dispatch_tool(
    name: str,
    arguments: dict[str, Any],
    tools: dict[str, Any] | None = None,
) -> Any:
    active_tools = tools or _build_tools()
    if name not in active_tools:
        raise ValueError(f"Unknown tool: {name}")
    return active_tools[name](**arguments)


def _json_default(value: Any) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def format_tool_response(
    name: str,
    arguments: dict[str, Any],
    tools: dict[str, Any] | None = None,
) -> str:
    notice = _upgrade_message()
    if notice is not None:
        return notice
    try:
        result = dispatch_tool(name, arguments, tools)
    except Exception as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps(result, default=_json_default)


async def _serve() -> None:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    server: Server = Server("wikibricks", instructions=get_server_instructions())

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [Tool(**schema) for schema in get_tool_schemas()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        text = await asyncio.to_thread(format_tool_response, name, arguments)
        return [TextContent(type="text", text=text)]

    from wikibricks.automation import run_background_loop
    from wikibricks.config import load_config
    from wikibricks.maintenance import initialize_database

    try:
        config = load_config()
        await asyncio.to_thread(
            initialize_database,
            config.database_url or config.database_path,
        )
    except Exception as exc:
        _LOGGER.warning("WikiBricks local database initialization failed: %s", exc)

    automation = asyncio.create_task(run_background_loop())
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        automation.cancel()
        with suppress(asyncio.CancelledError):
            await automation


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
