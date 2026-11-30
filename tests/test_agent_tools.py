from __future__ import annotations

from pathlib import Path

from wikibricks import make_agent_tools


def test_agent_tools_write_and_promote_local_pages(tmp_path: Path):
    tools = make_agent_tools(str(tmp_path / "memory.db"))

    assert set(tools) == {"wiki_write_page", "wiki_promote_answer"}
    written = tools["wiki_write_page"](
        path="topics/source",
        title="Source",
        summary="Local source",
        body="SQLite evidence",
        page_type="synthesis",
        tags=["local"],
    )
    promoted = tools["wiki_promote_answer"](
        question="Where is memory stored?",
        answer="In local SQLite.",
        source_paths=["topics/source", "topics/missing"],
    )

    assert written == {"path": "topics/source", "status": "ok"}
    assert promoted["path"].startswith("synthesis/")
    assert promoted["cited"] == 1


def test_agent_tools_have_harness_neutral_contracts(tmp_path: Path):
    tools = make_agent_tools(str(tmp_path / "memory.db"))

    assert "Create or update a wiki page" in tools["wiki_write_page"].__doc__
    assert "Promote a chat answer" in tools["wiki_promote_answer"].__doc__


def test_agent_tools_accept_client_and_promote_with_session_sources(tmp_path: Path):
    from wikibricks import WikiClient
    from wikibricks.models import SessionEvent, SessionRecord

    client = WikiClient(tmp_path / "tools.db")
    client.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="sess-promote",
            user_id="u",
            events=[SessionEvent("0", "user", "session fact")],
        )
    )
    session_path = next(p["path"] for p in client.list_pages() if p["page_type"] == "session")
    tools = make_agent_tools(client=client)
    tools["wiki_write_page"](
        path="topics/source",
        title="Source",
        summary="Summary",
        body="Body",
    )

    promoted = tools["wiki_promote_answer"](
        question="How does promotion handle sessions?",
        answer="It links wiki pages and lists session sources.",
        source_paths=["topics/source", session_path],
    )

    assert promoted["cited"] == 1
    page = client.read_page(promoted["path"])
    assert page is not None
    assert session_path in page["content"]["body"]
    assert "## Sources" in page["content"]["body"]
    assert [n["path"] for n in client.graph_neighbors(promoted["path"])] == ["topics/source"]
