from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from wikibricks import WikiClient
from wikibricks.mcp_server import (
    dispatch_tool,
    format_tool_response,
    get_server_instructions,
    get_tool_schemas,
)
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.storage.sqlite_store import SQLiteStore

EXPECTED_TOOLS = {
    "wiki_search",
    "wiki_read_full",
    "wiki_index",
    "wiki_write_page",
    "wiki_promote_answer",
}


def _result_json(result):
    assert not result.isError
    return json.loads(result.content[0].text)


def test_tool_contract_is_harness_and_backend_neutral():
    schemas = get_tool_schemas()

    assert {schema["name"] for schema in schemas} == EXPECTED_TOOLS
    descriptions = " ".join(schema["description"] for schema in schemas).lower()
    assert "claude" not in descriptions
    assert "databricks" not in descriptions
    assert "vector search" not in descriptions


def test_server_instructions_preserve_the_compounding_wiki_workflow():
    instructions = get_server_instructions().lower()

    for concept in (
        "raw sources",
        "wiki pages",
        "incrementally",
        "ingest",
        "query",
        "lint",
        "cross-reference",
    ):
        assert concept in instructions
    assert "recording a session does not" in instructions
    assert "at the start of every task" in instructions
    assert "without asking the user" in instructions
    assert "claude" not in instructions
    assert "databricks" not in instructions


def test_all_five_tools_work_over_stdio_without_databricks_or_outbound_network(
    tmp_path: Path,
):
    database_path = tmp_path / "wikibricks.db"
    store = SQLiteStore(database_path)
    store.migrate()
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id="raw-evidence",
            user_id="u",
            events=[SessionEvent("0", "user", "raw evidence marker")],
        )
    )
    guard = tmp_path / "sitecustomize.py"
    guard.write_text(
        "import socket\n"
        "_connect = socket.socket.connect\n"
        "def _local_only(self, address):\n"
        "    if self.family != socket.AF_UNIX:\n"
        "        raise OSError('outbound network disabled by test')\n"
        "    return _connect(self, address)\n"
        "socket.socket.connect = _local_only\n"
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DATABRICKS_")
    }
    environment["WIKIBRICKS_DATABASE_PATH"] = str(database_path)
    environment["WIKIBRICKS_AUTOMATION_ENABLED"] = "false"
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), str(Path(__file__).resolve().parents[1] / "src")]
    )

    async def exercise() -> None:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "wikibricks.mcp_server"],
            env=environment,
        )
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialized = await session.initialize()
                assert "persistent, compounding artifact" in initialized.instructions
                listed = await session.list_tools()
                assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS

                written = _result_json(
                    await session.call_tool(
                        "wiki_write_page",
                        {
                            "path": "topics/mcp-local",
                            "title": "MCP local",
                            "summary": "Offline memory",
                            "body": "Stored in local SQLite",
                        },
                    )
                )
                assert written["status"] == "ok"

                searched = _result_json(
                    await session.call_tool("wiki_search", {"query": "offline memory", "k": 5})
                )
                assert searched[0]["path"] == "topics/mcp-local"

                evidence = _result_json(
                    await session.call_tool("wiki_search", {"query": "raw evidence marker"})
                )
                assert evidence[0]["page_type"] == "session"

                read = _result_json(
                    await session.call_tool("wiki_read_full", {"path": "topics/mcp-local"})
                )
                assert read["content"]["body"] == "Stored in local SQLite"

                indexed = _result_json(await session.call_tool("wiki_index", {}))
                assert [page["path"] for page in indexed] == ["topics/mcp-local"]

                promoted = _result_json(
                    await session.call_tool(
                        "wiki_promote_answer",
                        {
                            "question": "Where is memory stored?",
                            "answer": "In SQLite.",
                            "source_paths": ["topics/mcp-local"],
                        },
                    )
                )
                assert promoted["cited"] == 1

    asyncio.run(exercise())


def test_dispatched_search_and_error_contract(tmp_path: Path):
    database_path = tmp_path / "wikibricks.db"
    store = SQLiteStore(database_path)
    store.migrate()
    store.write_page("topics/search", "Search", {"body": "Focused search marker"})
    wiki_client = WikiClient(database_path=database_path)
    tools = {
        "wiki_search": lambda query, k=5: wiki_client.search(query, num_results=k),
        "wiki_read_full": wiki_client.read_page,
    }

    searched = dispatch_tool("wiki_search", {"query": "focused search marker"}, tools)
    assert searched[0]["snippet"] == "Focused search marker"
    assert "content_text" not in searched[0]

    read = dispatch_tool("wiki_read_full", {"path": "topics/search"}, tools)
    assert read["content"]["body"] == "Focused search marker"

    unknown = json.loads(format_tool_response("wiki_unknown", {}, tools))
    missing_query = json.loads(format_tool_response("wiki_search", {}, tools))
    assert unknown["error"].startswith("Unknown tool:")
    assert "query" in missing_query["error"].lower()


def test_tool_schema_preserves_required_inputs_and_five_names():
    schemas = {schema["name"]: schema for schema in get_tool_schemas()}
    assert set(schemas) == EXPECTED_TOOLS
    assert schemas["wiki_search"]["inputSchema"]["required"] == ["query"]
    assert schemas["wiki_read_full"]["inputSchema"]["required"] == ["path"]
    assert schemas["wiki_index"]["inputSchema"]["required"] == []
    assert schemas["wiki_write_page"]["inputSchema"]["required"] == [
        "path",
        "title",
        "summary",
        "body",
    ]
    assert schemas["wiki_promote_answer"]["inputSchema"]["required"] == [
        "question",
        "answer",
    ]
    # Optional neutral parameters added for v0.19.0
    assert {"project", "mode"}.issubset(schemas["wiki_search"]["inputSchema"]["properties"])
    assert {"expected_version", "source_paths", "harness"}.issubset(
        schemas["wiki_write_page"]["inputSchema"]["properties"]
    )


def test_two_independent_stdio_clients_exchange_checkpoint_offline_with_guards(tmp_path: Path):
    from wikibricks.projects import register_project

    database_path = tmp_path / "shared-handoff.db"
    store = SQLiteStore(database_path)
    store.migrate()
    register_project(
        store,
        project_key="alpha-api",
        label="Alpha API",
        workspace_root="/repos/alpha/api",
        topic_path="topics/alpha-api",
    )
    register_project(
        store,
        project_key="beta-api",
        label="Beta API",
        workspace_root="/repos/beta/api",
        topic_path="topics/beta-api",
    )
    store.write_page(
        "topics/alpha-api",
        "Alpha API",
        {"summary": "Schema compatibility decision", "body": "Keep v1 columns readable."},
        tags=["project:alpha-api"],
    )

    guard = tmp_path / "sitecustomize.py"
    guard.write_text(
        "import socket\n"
        "_connect = socket.socket.connect\n"
        "def _local_only(self, address):\n"
        "    if self.family != socket.AF_UNIX:\n"
        "        raise OSError('outbound network disabled by test')\n"
        "    return _connect(self, address)\n"
        "socket.socket.connect = _local_only\n"
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DATABRICKS_")
    }
    environment["WIKIBRICKS_DATABASE_PATH"] = str(database_path)
    environment["WIKIBRICKS_AUTOMATION_ENABLED"] = "false"
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), str(Path(__file__).resolve().parents[1] / "src")]
    )

    checkpoint_args = {
        "path": "projects/alpha-api/handoff",
        "title": "Alpha API handoff",
        "summary": "Schema upgrade passed locally.",
        "body": (
            "## Completed\n- Ran the upgrade on a disposable database.\n\n"
            "## Open items\n- Check restore compatibility.\n\n"
            "## Next action\nRun the restore test."
        ),
        "page_type": "concept",
        "expected_version": 0,
        "source_paths": ["topics/alpha-api"],
        "harness": "codex",
    }

    async def exercise() -> None:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "wikibricks.mcp_server"],
            env=environment,
        )
        async with stdio_client(server) as (r1, w1), stdio_client(server) as (r2, w2):
            async with ClientSession(r1, w1) as client_a, ClientSession(r2, w2) as client_b:
                await client_a.initialize()
                await client_b.initialize()

                # Missing expected_version on checkpoint path is rejected even if handoff tag omitted.
                missing_ver = _result_json(
                    await client_a.call_tool(
                        "wiki_write_page",
                        {k: v for k, v in checkpoint_args.items() if k != "expected_version"},
                    )
                )
                assert "error" in missing_ver
                assert "expected_version" in missing_ver["error"]

                # Client A saves checkpoint with expected_version=0.
                saved = _result_json(await client_a.call_tool("wiki_write_page", checkpoint_args))
                assert saved["status"] == "ok"
                assert saved["version"] == 1
                assert "archive sync" in saved["sync_note"].lower()

                outbox_after_first = store.outbox_count()

                # Identical replay by Client A is a no-op.
                replayed = _result_json(await client_a.call_tool("wiki_write_page", checkpoint_args))
                assert replayed["status"] == "unchanged"
                assert replayed["version"] == 1
                assert store.outbox_count() == outbox_after_first

                # Client B immediately resumes offline before any session capture.
                brief = _result_json(
                    await client_b.call_tool(
                        "wiki_search",
                        {"query": "", "project": "alpha-api", "mode": "resume"},
                    )
                )
                assert brief["status"] == "ok"
                assert brief["project_key"] == "alpha-api"
                assert brief["version"] == 1
                assert brief["source_harness"] == "codex"
                assert brief["next_action"] == "Run the restore test."
                assert "Check restore compatibility." in brief["open_items"]
                assert any(ref["path"] == "topics/alpha-api" for ref in brief["references"])
                assert len(brief["references"]) <= 5
                assert len(brief["briefing"]) <= 2000

                # Divergent stale write by Client B with expected_version=0 gets a conflict.
                stale = _result_json(
                    await client_b.call_tool(
                        "wiki_write_page",
                        {
                            **checkpoint_args,
                            "summary": "Conflicting stale summary",
                            "expected_version": 0,
                        },
                    )
                )
                assert "error" in stale
                assert "conflict" in stale["error"].lower()

                # Different project never sees alpha-api's checkpoint.
                beta_brief = _result_json(
                    await client_b.call_tool(
                        "wiki_search",
                        {"query": "", "project": "beta-api", "mode": "resume"},
                    )
                )
                assert beta_brief["status"] == "empty"
                assert beta_brief["next_action"] is None
                assert "Run the restore test" not in beta_brief["briefing"]

    asyncio.run(exercise())

