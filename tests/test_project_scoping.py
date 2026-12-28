"""Scoped project retrieval, graph expansion isolation, and v0.18 upgrade parity tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from wikibricks.client import WikiClient
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.projects import (
    AmbiguousProjectError,
    project_membership,
    register_project,
)
from wikibricks.storage.sqlite_store import SQLiteStore


def _session(
    external_id: str,
    workspace: str | None,
    text: str,
    *,
    harness: str = "omnigent",
    metadata: dict | None = None,
) -> SessionRecord:
    return SessionRecord(
        harness=harness,
        external_id=external_id,
        user_id="alex",
        agent="codex",
        workspace=workspace,
        events=[SessionEvent("e1", "user", text)],
        metadata={"title": external_id, **(metadata or {})},
    )


def test_scoped_search_blocks_foreign_hits_cross_project_edges_and_aliases(tmp_path: Path):
    client = WikiClient(tmp_path / "memory.db")
    register_project(
        client.store,
        project_key="alpha-api",
        label="Example API",
        workspace_root="/repos/alpha/api",
        topic_path="topics/alpha-api",
    )
    register_project(
        client.store,
        project_key="beta-api",
        label="Example API",
        workspace_root="/repos/beta/api",
        topic_path="topics/beta-api",
    )

    client.write_page(
        "topics/alpha-api",
        "Alpha API",
        {"summary": "Alpha migration overview", "body": "Alpha schema migration notes."},
        tags=["project:alpha-api"],
    )
    client.write_page(
        "topics/beta-api",
        "Beta API",
        {
            "summary": "Beta migration secret token",
            "body": "Beta migration rollback plan with foreign-only-phrase.",
        },
        tags=["project:beta-api"],
    )
    # Cross-project high-signal link that must NOT leak beta into alpha via graph expansion.
    client.commit_edges(
        [
            {
                "source_path": "topics/alpha-api",
                "target_path": "topics/beta-api",
                "link_type": "cites",
                "origin": "manual",
            }
        ]
    )
    # Alias pointing to foreign page must NOT leak into alpha.
    with client.store.connection(write=True) as conn:
        beta_id = conn.execute(
            "SELECT page_id FROM pages WHERE path = 'topics/beta-api'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO page_aliases(alias_path, target_page_id, created_at) "
            "VALUES ('projects/alpha-api/aliased-beta', ?, '2026-12-20T00:00:00+00:00')",
            (beta_id,),
        )

    # Sessions for alpha, beta, and unfiled generic workspace.
    client.ingest_session(_session("s-alpha", "/repos/alpha/api", "migration checklist for alpha"))
    client.ingest_session(_session("s-beta", "/repos/beta/api", "migration checklist for beta"))
    client.ingest_session(_session("s-unfiled", "/Users/u/code", "migration checklist unfiled"))

    # Scoped search for alpha-api: only alpha pages & sessions, no beta via edge, no unfiled.
    alpha_hits = client.search("migration", num_results=10, project="alpha-api")
    alpha_paths = [hit["path"] for hit in alpha_hits]
    assert "topics/alpha-api" in alpha_paths
    assert any("s-alpha" in path for path in alpha_paths)
    assert "topics/beta-api" not in alpha_paths
    assert all("s-beta" not in path for path in alpha_paths)
    assert all("s-unfiled" not in path for path in alpha_paths)

    # Searching a foreign-only term inside alpha returns empty (no global fallback).
    assert client.search("foreign-only-phrase", num_results=5, project="alpha-api") == []

    # Scoped read via alias pointing to foreign page returns None.
    assert client.store.read_page("projects/alpha-api/aliased-beta", project="alpha-api") is None
    assert client.store.read_page("topics/beta-api", project="alpha-api") is None
    assert client.store.read_page("topics/alpha-api", project="alpha-api") is not None

    # Scoped graph_neighbors blocks cross-project edge.
    assert client.graph_neighbors("topics/alpha-api", depth=1, project="alpha-api") == []
    # Unscoped graph_neighbors still sees the edge.
    assert [n["path"] for n in client.graph_neighbors("topics/alpha-api", depth=1)] == [
        "topics/beta-api"
    ]

    # Ambiguous shared label raises AmbiguousProjectError rather than picking arbitrarily.
    with pytest.raises(AmbiguousProjectError):
        client.search("migration", project="Example API")

    # Global unscoped search still sees both projects.
    global_paths = {hit["path"] for hit in client.search("migration", num_results=10)}
    assert "topics/alpha-api" in global_paths
    assert "topics/beta-api" in global_paths


def test_scoped_search_filters_before_limits_so_foreign_hits_cannot_hide_local_match(
    tmp_path: Path,
):
    client = WikiClient(tmp_path / "limits.db")
    register_project(
        client.store,
        project_key="local-proj",
        label="Local Project",
        workspace_root="/repos/local",
        topic_path="topics/local-proj",
    )
    register_project(
        client.store,
        project_key="noisy-proj",
        label="Noisy Project",
        workspace_root="/repos/noisy",
        topic_path="topics/noisy-proj",
    )

    # 30 high-scoring foreign pages with repeated term "checkpoint".
    for idx in range(30):
        client.write_page(
            f"projects/noisy-proj/note-{idx:02d}",
            f"Checkpoint {idx}",
            {
                "summary": "checkpoint checkpoint checkpoint",
                "body": "checkpoint " * 20,
            },
            tags=["project:noisy-proj"],
        )

    # Single modest local page mentioning "checkpoint" once.
    client.write_page(
        "topics/local-proj",
        "Local Overview",
        {"summary": "Overview", "body": "We agreed on one checkpoint rule."},
        tags=["project:local-proj"],
    )

    hits = client.search("checkpoint", num_results=3, project="local-proj")
    assert [hit["path"] for hit in hits] == ["topics/local-proj"]

    with client.store.connection() as conn:
        membership = project_membership(conn, "local-proj")
    assert "topics/local-proj" in membership.page_paths
    assert all("noisy-proj" not in path for path in membership.page_paths)


def test_v018_upgrade_migration_preserves_evidence_and_outbox_with_fresh_parity(tmp_path: Path):
    legacy_db = tmp_path / "v018.db"
    fresh_db = tmp_path / "fresh.db"

    # Build a v0.18 schema (only migrations 0001..0004).
    migration_dir = Path(__file__).resolve().parents[1] / "src/wikibricks/sql/sqlite"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for name in (
            "0001_core.sql",
            "0002_sync.sql",
            "0003_backfill_late_tables.sql",
            "0004_session_topics.sql",
        ):
            for stmt in (migration_dir / name).read_text().split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at) VALUES (?, '2026-12-01T00:00:00+00:00')",
                (name,),
            )
        conn.commit()
    finally:
        conn.close()

    # Populate data on v0.18 schema without running new migrations yet.
    source_store = SQLiteStore(tmp_path / "source.db")
    source_store.migrate()
    source_store.write_page("topics/existing", "Existing", {"summary": "s", "body": "b"})
    source_store.ingest_session(_session("legacy-s1", "/repos/legacy", "old event text"))
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute("ATTACH DATABASE ? AS source", (str(tmp_path / "source.db"),))
        for table in (
            "pages",
            "page_versions",
            "sessions",
            "session_events",
            "session_event_versions",
            "sync_outbox",
        ):
            conn.execute(f"INSERT INTO main.{table} SELECT * FROM source.{table}")
        conn.commit()
    finally:
        conn.close()
    legacy_store = SQLiteStore(legacy_db)
    outbox_before = legacy_store.outbox_count()
    events_before = legacy_store.read_session_events("omnigent", "legacy-s1")

    # Upgrade to v0.19 schema.
    legacy_store.migrate()
    SQLiteStore(fresh_db).migrate()

    assert legacy_store.outbox_count() == outbox_before
    assert legacy_store.read_session_events("omnigent", "legacy-s1") == events_before
    assert legacy_store.read_page("topics/existing")["version"] == 1

    def _objects(db_path: Path) -> set[tuple[str, str]]:
        c = sqlite3.connect(db_path)
        try:
            rows = c.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'index') "
                "AND name NOT LIKE '%_fts%' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            return {(r[0], r[1]) for r in rows}
        finally:
            c.close()

    assert _objects(legacy_db) == _objects(fresh_db)


def test_config_project_mappings_and_omnigent_list_metadata_fallback(tmp_path: Path):
    from wikibricks.adapters.omnigent_export import export_to_session
    from wikibricks.config import load_config
    from wikibricks.projects import resolve_project

    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(
        "version: 1\n"
        "projects:\n"
        "  team-alpha-api:\n"
        "    label: Example API\n"
        "    workspaces:\n"
        "      - /repos/team-alpha/api\n"
        "    topic_path: topics/team-alpha-api\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, home=tmp_path / "home", environ={})
    store = SQLiteStore(tmp_path / "cfg.db")
    store.migrate()

    # 0.26 export omits project_id in session_meta; list_metadata supplies it.
    lines = [
        '{"record_type":"session_meta","id":"og-list","harness":"cursor-native",'
        '"workspace":"/tmp/work","created_at":1790447500,"updated_at":1790447520,'
        '"title":"0.26 export","archived":false,"agent_name":"Cursor"}',
        '{"record_type":"item","id":"u1","type":"message","role":"user","content":"hi"}',
    ]
    rec = export_to_session(
        lines,
        user_id="alex",
        server="https://og.example.invalid",
        list_metadata={"project": {"id": "p-99", "name": "Remote Service"}},
    )
    assert rec is not None
    assert rec.harness == "omnigent"
    assert rec.metadata["omnigent_harness"] == "cursor-native"
    assert rec.metadata["omnigent_project_id"] == "p-99"
    assert rec.metadata["omnigent_project_name"] == "Remote Service"
    store.ingest_session(rec)

    with store.connection() as conn:
        ws_res = resolve_project(conn, workspace="/repos/team-alpha/api/src", config=cfg)
        assert ws_res.resolved
        assert ws_res.project_key == "team-alpha-api"
        assert ws_res.reason == "configured_workspace"

        og_res = resolve_project(
            conn,
            omnigent_server="https://og.example.invalid",
            omnigent_project_id="p-99",
            config=cfg,
        )
        assert og_res.resolved
        assert og_res.label == "Remote Service"
        assert og_res.reason == "omnigent_project_id"
