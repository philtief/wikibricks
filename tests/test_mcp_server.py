from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import types
from mcp.server import Server

from wikibricks.mcp_server import _build_tools, _serve, dispatch_tool, format_tool_response


def test_dispatch_tool_uses_injected_tools():
    def write(path: str, title: str, summary: str, body: str) -> dict[str, str]:
        return {"path": path, "title": title, "summary": summary, "body": body}

    tools = {"wiki_write_page": write}
    result = dispatch_tool(
        "wiki_write_page",
        {
            "path": "topics/mcp",
            "title": "MCP",
            "summary": "Contract",
            "body": "body",
        },
        tools,
    )

    assert result == {
        "path": "topics/mcp",
        "title": "MCP",
        "summary": "Contract",
        "body": "body",
    }


def test_dispatch_tool_rejects_unknown_tools():
    with pytest.raises(ValueError, match="Unknown tool: wiki_unknown"):
        dispatch_tool("wiki_unknown", {}, {"wiki_search": lambda query: []})


def test_format_tool_response_serializes_and_preserves_errors():
    class Timestamp:
        def isoformat(self) -> str:
            return "2026-01-01T00:00:00+00:00"

    result = json.loads(
        format_tool_response(
            "wiki_search",
            {"query": "needle"},
            {"wiki_search": lambda query: [{"when": Timestamp()}]},
        )
    )
    error = json.loads(
        format_tool_response(
            "wiki_search",
            {"query": "needle"},
            {"wiki_search": lambda query: 1 / 0},
        )
    )

    assert result == [{"when": "2026-01-01T00:00:00+00:00"}]
    assert error == {"error": "division by zero"}


def test_build_tools_binds_all_local_backends(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(tmp_path / "wikibricks.db"))

    tools = _build_tools()
    write = tools["wiki_write_page"](
        path="topics/local",
        title="Local",
        summary="Bound to local SQLite",
        body="Local backend marker",
    )
    promoted = tools["wiki_promote_answer"](
        question="Where is memory stored?",
        answer="In local SQLite.",
        source_paths=["topics/local"],
    )

    assert write == {"path": "topics/local", "status": "ok"}
    assert promoted == {"path": promoted["path"], "cited": 1}
    assert tools["wiki_search"]("local backend marker")[0]["path"] == "topics/local"
    assert tools["wiki_read_full"]("topics/local")["content"]["body"] == (
        "Local backend marker"
    )
    indexed = tools["wiki_index"]()
    assert "topics/local" in [page["path"] for page in indexed]
    assert indexed[-1]["path"] == "_meta/capture-status"
    assert next(page for page in indexed if page["path"] == "topics/local")[
        "page_type"
    ] == "concept"
    assert indexed[-1]["page_type"] == "warning"
    assert "memory capture has stopped" in indexed[-1]["summary"]


def test_serve_logs_database_initialization_failures(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(tmp_path))
    monkeypatch.setenv("WIKIBRICKS_AUTOMATION_ENABLED", "false")
    servers: list[Server] = []

    class RecordingServer(Server):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

        async def run(self, read_stream, write_stream, initialization_options, **_):
            self.run_streams = (read_stream, write_stream)

    @asynccontextmanager
    async def fake_stdio():
        yield ("read-stream", "write-stream")

    monkeypatch.setattr("mcp.server.Server", RecordingServer)
    monkeypatch.setattr("mcp.server.stdio.stdio_server", fake_stdio)

    async def exercise():
        await _serve()

    asyncio.run(exercise())

    assert servers[0].run_streams == ("read-stream", "write-stream")
    assert "WikiBricks local database initialization failed" in caplog.text


def test_stdio_handlers_cover_tool_dispatch_and_validation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(tmp_path / "wikibricks.db"))
    monkeypatch.setenv("WIKIBRICKS_AUTOMATION_ENABLED", "false")

    servers: list[Server] = []

    class RecordingServer(Server):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

        async def run(self, read_stream, write_stream, initialization_options, **_):
            self.run_streams = (read_stream, write_stream)
            self.initialization_options = initialization_options

    @asynccontextmanager
    async def fake_stdio():
        yield ("read-stream", "write-stream")

    monkeypatch.setattr("mcp.server.Server", RecordingServer)
    monkeypatch.setattr("mcp.server.stdio.stdio_server", fake_stdio)

    async def exercise():
        await _serve()
        server = servers[0]
        assert server.name == "wikibricks"
        assert server.run_streams == ("read-stream", "write-stream")

        listed = await server.request_handlers[types.ListToolsRequest](
            types.ListToolsRequest()
        )
        assert [tool.name for tool in listed.root.tools] == [
            "wiki_search",
            "wiki_read_full",
            "wiki_index",
            "wiki_write_page",
            "wiki_promote_answer",
        ]

        call_handler = server.request_handlers[types.CallToolRequest]
        params = types.CallToolRequestParams(
            name="wiki_search",
            arguments={"query": "anything"},
        )
        success = await call_handler(types.CallToolRequest(params=params))
        assert success.root.isError is False
        assert json.loads(success.root.content[0].text) == []

        missing = await call_handler(
            types.CallToolRequest(
                params=types.CallToolRequestParams(name="wiki_search", arguments={})
            )
        )
        assert missing.root.isError is True
        assert "query" in missing.root.content[0].text

        unknown = await call_handler(
            types.CallToolRequest(
                params=types.CallToolRequestParams(name="wiki_unknown", arguments={})
            )
        )
        assert unknown.root.isError is False
        assert "Unknown tool: wiki_unknown" in unknown.root.content[0].text

        malformed_request = types.CallToolRequest.model_construct(
            params=types.CallToolRequestParams.model_construct(
                name="wiki_search",
                arguments="not-an-object",
            )
        )
        malformed = await call_handler(malformed_request)
        assert malformed.root.isError is True
        assert "Input validation error" in malformed.root.content[0].text

    asyncio.run(exercise())


def test_build_tools_works_with_postgres_url_and_caches_migrations(
    tmp_path: Path,
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
):
    from wikibricks.storage.sqlite_store import SQLiteStore

    # 1. Postgres backend: make_agent_tools must not receive str(None) == "None".
    monkeypatch.setenv("WIKIBRICKS_DATABASE_URL", postgres_url)
    monkeypatch.delenv("WIKIBRICKS_DATABASE_PATH", raising=False)
    pg_tools = _build_tools()
    result = pg_tools["wiki_write_page"](
        path="topics/pg-mcp",
        title="PG MCP",
        summary="Stored in postgres",
        body="postgres body",
    )
    assert result == {"path": "topics/pg-mcp", "status": "ok"}
    assert pg_tools["wiki_read_full"]("topics/pg-mcp")["title"] == "PG MCP"

    # 2. SQLite caching: calling dispatch_tool multiple times migrates only once.
    monkeypatch.delenv("WIKIBRICKS_DATABASE_URL", raising=False)
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(tmp_path / "cached.db"))
    migrate_calls = 0
    real_migrate = SQLiteStore.migrate

    def counting_migrate(self):
        nonlocal migrate_calls
        migrate_calls += 1
        return real_migrate(self)

    monkeypatch.setattr(SQLiteStore, "migrate", counting_migrate)

    dispatch_tool("wiki_search", {"query": "first"})
    dispatch_tool("wiki_search", {"query": "second"})
    dispatch_tool("wiki_index", {})

    assert migrate_calls == 1


def test_call_tool_runs_in_worker_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import threading

    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(tmp_path / "thread.db"))
    monkeypatch.setenv("WIKIBRICKS_AUTOMATION_ENABLED", "false")
    servers: list[Server] = []
    call_threads: list[int] = []

    class RecordingServer(Server):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

        async def run(self, read_stream, write_stream, initialization_options, **_):
            pass

    @asynccontextmanager
    async def fake_stdio():
        yield ("read-stream", "write-stream")

    real_format = format_tool_response

    def recording_format(name, arguments, tools=None):
        call_threads.append(threading.get_ident())
        return real_format(name, arguments, tools)

    monkeypatch.setattr("mcp.server.Server", RecordingServer)
    monkeypatch.setattr("mcp.server.stdio.stdio_server", fake_stdio)
    monkeypatch.setattr("wikibricks.mcp_server.format_tool_response", recording_format)

    async def exercise():
        loop_thread = threading.get_ident()
        await _serve()
        call_handler = servers[0].request_handlers[types.CallToolRequest]
        await call_handler(
            types.CallToolRequest(
                params=types.CallToolRequestParams(
                    name="wiki_search",
                    arguments={"query": "anything"},
                )
            )
        )
        assert len(call_threads) == 1
        assert call_threads[0] != loop_thread

    asyncio.run(exercise())


def test_tool_call_reports_an_upgrade_without_touching_database_or_config(
    monkeypatch: pytest.MonkeyPatch,
):
    from wikibricks import mcp_server

    now = [1000.0]
    installed = ["0.18.0"]
    monkeypatch.setattr(mcp_server, "_monotonic", lambda: now[0])
    monkeypatch.setattr(mcp_server, "_installed_version", lambda: installed[0])
    monkeypatch.setattr(mcp_server, "_GUARD", {})
    mcp_server._start_version_guard()
    monkeypatch.setattr(
        mcp_server,
        "_build_tools",
        lambda: pytest.fail("the database must not be opened after an upgrade"),
    )
    monkeypatch.setattr(
        "wikibricks.config.load_config",
        lambda *a, **k: pytest.fail("config must not be loaded after an upgrade"),
    )
    tools = {"wiki_search": lambda query: ["ok"]}

    installed[0] = "0.19.0"
    now[0] += 29
    before_interval = format_tool_response("wiki_search", {"query": "x"}, tools)
    now[0] += 2
    text = format_tool_response("wiki_search", {"query": "x"}, None)

    assert json.loads(before_interval) == ["ok"]
    assert text == (
        "WikiBricks was upgraded from 0.18.0 to 0.19.0 while this MCP server was running. "
        "Restart it: reconnect the wikibricks MCP server (for example /mcp) or restart the client."
    )


def test_version_guard_rereads_at_most_every_thirty_seconds(monkeypatch: pytest.MonkeyPatch):
    from wikibricks import mcp_server

    now = [0.0]
    reads: list[str] = []

    def installed() -> str:
        reads.append("read")
        return "0.18.0"

    monkeypatch.setattr(mcp_server, "_monotonic", lambda: now[0])
    monkeypatch.setattr(mcp_server, "_installed_version", installed)
    monkeypatch.setattr(mcp_server, "_GUARD", {})
    mcp_server._start_version_guard()
    for _ in range(5):
        now[0] += 5
        assert mcp_server._upgrade_message() is None
    now[0] += 6
    assert mcp_server._upgrade_message() is None

    assert len(reads) == 2


def test_version_guard_is_silent_when_the_version_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
):
    from wikibricks import mcp_server

    now = [0.0]
    installed: list[str | None] = [None]
    monkeypatch.setattr(mcp_server, "_monotonic", lambda: now[0])
    monkeypatch.setattr(mcp_server, "_installed_version", lambda: installed[0])
    monkeypatch.setattr(mcp_server, "_GUARD", {})
    mcp_server._start_version_guard()
    now[0] += 60
    assert mcp_server._upgrade_message() is None

    installed[0] = "0.19.0"
    now[0] += 60
    assert mcp_server._upgrade_message() is None

    monkeypatch.setattr(mcp_server, "_GUARD", {})
    mcp_server._start_version_guard()
    installed[0] = None
    now[0] += 60
    assert mcp_server._upgrade_message() is None
