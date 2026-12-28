from __future__ import annotations

from pathlib import Path

import pytest

from wikibricks import WikiClient


def test_wiki_client_uses_a_local_sqlite_file(tmp_path: Path):
    database_path = tmp_path / "memory.db"
    client = WikiClient(database_path)
    client.write_page(
        "topics/local",
        "Local",
        {"summary": "local", "body": "sqlite"},
    )

    assert isinstance(client, WikiClient)
    assert client.database_path == database_path
    assert client.read_page("topics/local")["content"]["body"] == "sqlite"


def test_wiki_client_rejects_removed_sql_warehouse_arguments():
    with pytest.raises(TypeError):
        WikiClient(warehouse_id="warehouse", workspace_client=object())


def test_wiki_client_consults_config_file_when_no_args_or_env_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    db_file = tmp_path / "from-config.db"
    config_file = tmp_path / "config.yml"
    config_file.write_text(f"database:\n  path: {db_file}\n")
    monkeypatch.delenv("WIKIBRICKS_DATABASE_URL", raising=False)
    monkeypatch.delenv("WIKIBRICKS_DATABASE_PATH", raising=False)
    monkeypatch.setenv("WIKIBRICKS_CONFIG", str(config_file))

    client = WikiClient()

    assert client.database_path == db_file


def test_promote_answer_skips_session_links_without_fk_error(tmp_path: Path):
    from wikibricks.models import SessionEvent, SessionRecord

    client = WikiClient(tmp_path / "promote.db")
    client.write_page("topics/alpha", "Alpha", {"summary": "a", "body": "alpha"})
    client.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="sess-1",
            user_id="u",
            events=[SessionEvent("0", "user", "session evidence")],
        )
    )
    page = client.read_page("topics/alpha")
    session_path = next(p["path"] for p in client.list_pages() if p["page_type"] == "session")
    session = client.read_page(session_path)
    assert page is not None and session is not None

    promoted_path = client.promote_answer(
        "What did we learn?",
        "Combining page and session evidence.",
        [page, session],
    )

    neighbors = client.graph_neighbors(promoted_path, link_types=["cites"])
    assert [n["path"] for n in neighbors] == ["topics/alpha"]


def test_list_pages_filters_ephemeral_stubs_and_bulk_write_appends_source_tag(
    tmp_path: Path,
):
    import json

    client = WikiClient(tmp_path / "ephemeral.db")
    client.write_page("topics/keep", "Keep", {"summary": "s", "body": "b"}, tags=["durable"])
    client.write_page(
        "topics/stub",
        "Stub",
        {"summary": "s", "body": "b"},
        tags=["ephemeral:stub"],
    )

    assert [p["path"] for p in client.list_pages()] == ["topics/keep"]
    assert [p["path"] for p in client.list_pages(include_ephemeral=True)] == [
        "topics/keep",
        "topics/stub",
    ]

    jsonl = tmp_path / "pages.jsonl"
    jsonl.write_text(
        json.dumps(
            {
                "path": "topics/bulk-one",
                "title": "Bulk One",
                "content": {"summary": "s", "body": "b"},
                "tags": ["existing"],
            }
        )
        + "\n"
        + json.dumps(
            {
                "path": "topics/bulk-two",
                "title": "Bulk Two",
                "content": {"summary": "s", "body": "b"},
            }
        )
        + "\n"
    )
    report = client.bulk_write_pages(str(jsonl), source_tag="source:batch-1")
    assert report == {"written": 2, "would_write": 2, "source_tag": "source:batch-1"}
    assert client.read_page("topics/bulk-one")["tags"] == ["existing", "source:batch-1"]
    assert client.read_page("topics/bulk-two")["tags"] == ["source:batch-1"]


def test_materialize_index_includes_graph_highlights_when_links_exist(tmp_path: Path):
    client = WikiClient(tmp_path / "index.db")
    client.write_page("topics/hub", "Core Hub", {"summary": "hub", "body": "hub"})
    client.write_page("topics/a", "Topic A", {"summary": "a", "body": "a"})
    client.write_page("topics/b", "Topic B", {"summary": "b", "body": "b"})
    client.commit_edges(
        [
            {"source_path": "topics/hub", "target_path": "topics/a", "link_type": "extends"},
            {"source_path": "topics/hub", "target_path": "topics/b", "link_type": "extends"},
        ]
    )

    message = client.materialize_index()
    assert message == "Materialized index with 3 pages"
    index_page = client.read_page("_meta/index")
    assert index_page is not None
    body = index_page["content"]["body"]
    assert "- [Core Hub](topics/hub)" in body
    assert "## Graph highlights" in body
    assert "topics/hub" in body

    # Calling again with identical graph is idempotent (no new version).
    client.materialize_index()
    assert len(client.history("_meta/index")) == 1


def test_wiki_client_trust_metadata_write_pages_read_and_search(tmp_path: Path):
    client = WikiClient(tmp_path / "trust.db")
    client.write_pages(
        [
            {
                "path": "topics/stale-client",
                "title": "Clienttrust",
                "content": {
                    "summary": "clienttrust",
                    "body": ("clienttrust spec " * 10).strip(),
                },
                "confidence": 1.0,
                "half_life_days": 15,
                "verified_at": "2026-01-01T00:00:00Z",
            },
            {
                "path": "topics/fresh-client",
                "title": "Fresh Clienttrust Note",
                "content": {"summary": "note", "body": "clienttrust note"},
                "confidence": 0.9,
                "half_life_days": 15,
                "verified_at": "2026-02-28T00:00:00Z",
            },
        ]
    )

    as_of = "2026-03-02T00:00:00Z"
    stale_page = client.read_page("topics/stale-client", as_of=as_of)
    fresh_page = client.read_page("topics/fresh-client", as_of=as_of)
    assert stale_page is not None and fresh_page is not None
    assert stale_page["stale"] is True
    assert stale_page["effective_confidence"] == 0.0625
    assert fresh_page["stale"] is False
    assert fresh_page["confidence"] == 0.9

    annotated = client.search("clienttrust", num_results=5, as_of=as_of)
    assert [hit["path"] for hit in annotated] == ["topics/stale-client", "topics/fresh-client"]
    assert annotated[0]["stale"] is True
    assert annotated[1]["stale"] is False

    reranked = client.search("clienttrust", num_results=5, freshness="rerank", as_of=as_of)
    assert [hit["path"] for hit in reranked] == ["topics/fresh-client", "topics/stale-client"]


@pytest.mark.parametrize("source", ["argument", "environment", "config"])
def test_a_postgres_url_is_refused_with_the_migration_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
):
    url = "postgresql://localhost/wikibricks"
    config_file = tmp_path / "config.yml"
    config_file.write_text(f'database:\n  url: "{url}"\n' if source == "config" else "{}\n")
    monkeypatch.setenv("WIKIBRICKS_CONFIG", str(config_file))
    monkeypatch.delenv("WIKIBRICKS_DATABASE_PATH", raising=False)
    monkeypatch.delenv("WIKIBRICKS_DATABASE_URL", raising=False)
    if source == "environment":
        monkeypatch.setenv("WIKIBRICKS_DATABASE_URL", url)

    with pytest.raises(RuntimeError, match="wikibricks migrate-postgres"):
        WikiClient(url) if source == "argument" else WikiClient()
