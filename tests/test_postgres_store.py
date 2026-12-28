from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.postgres_store import MAX_SEARCH_CHUNK_BYTES, PostgresStore


def _session(events: list[SessionEvent]) -> SessionRecord:
    return SessionRecord(
        harness="omnigent",
        external_id="conversation-1",
        user_id="u",
        agent="codex-native-ui",
        workspace="/tmp/project",
        started_at="2026-08-30T10:00:00Z",
        updated_at="2026-08-30T11:00:00Z",
        events=events,
        metadata={"title": "PostgreSQL memory design"},
    )


def test_migrations_are_repeatable_and_create_required_indexes(postgres_url: str):
    store = PostgresStore(postgres_url)
    store.migrate()
    store.migrate()

    with store.connection() as conn:
        extension = conn.execute(
            "SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'"
        ).fetchone()
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            ).fetchall()
        }
        migration_count = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]

    assert extension == ("pg_trgm",)
    assert {"page_search_chunks_vector_idx", "session_search_chunks_vector_idx"} <= indexes
    assert {"pages_path_trgm_idx", "page_versions_title_trgm_idx"} <= indexes
    assert {"pages_active_path_idx", "curation_conflicts_pending_idx"} <= indexes
    assert {"projects_omnigent_idx", "projects_workspace_idx", "session_projects_key_idx"} <= indexes
    assert "archive_events_message_text_idx" in indexes
    assert migration_count == 9


def test_store_exposes_focused_repositories(store: PostgresStore):
    assert store.pages.store is store
    assert store.sessions.store is store
    assert store.search_index.store is store
    assert store.outbox.store is store
    assert store.graph.store is store


def test_page_write_is_transactional_and_keeps_immutable_history(store: PostgresStore):
    assert store.write_page("topics/postgres", "Postgres", {"summary": "one", "body": "alpha"})
    assert store.write_page("topics/postgres", "Postgres 2", {"summary": "two", "body": "beta"})

    page = store.read_page("topics/postgres")
    history = store.history("topics/postgres")

    assert page is not None
    assert page["version"] == 2
    assert page["content"]["body"] == "beta"
    assert [row["version"] for row in history] == [2, 1]
    assert store.outbox_count() == 2


def test_page_write_rolls_back_every_side_effect(store: PostgresStore):
    def fail(stage: str) -> None:
        if stage == "before_commit":
            raise RuntimeError("injected failure")

    failing = PostgresStore(store.database_url, failpoint=fail)
    with pytest.raises(RuntimeError, match="injected failure"):
        failing.write_page("topics/rollback", "Rollback", {"summary": "s", "body": "b"})

    assert store.read_page("topics/rollback") is None
    assert store.outbox_count() == 0


def test_full_text_search_uses_bounded_chunks(store: PostgresStore):
    body = ("paragraph about lakebase and transactional memory\n\n" * 5000).strip()
    store.write_page("topics/lakebase", "Lakebase archive", {"summary": "archive", "body": body})

    hits = store.search("transactional memory")
    with store.connection() as conn:
        largest = conn.execute(
            "SELECT max(octet_length(substring(v.content_text FROM c.start_offset + 1 "
            "FOR c.end_offset - c.start_offset))) "
            "FROM page_search_chunks c JOIN page_versions v USING (version_id)"
        ).fetchone()[0]

    assert hits[0]["path"] == "topics/lakebase"
    assert largest <= MAX_SEARCH_CHUNK_BYTES


def test_search_keeps_weak_page_matches_before_strong_sessions(store: PostgresStore):
    tokens = "lakebase remote maintenance staging"
    for index in range(3):
        store.write_page(
            f"topics/lakebase-{index}",
            f"Lakebase page {index}",
            # PostgreSQL websearch_to_tsquery requires every term to match.
            {"body": "filler " * 40 + f"{tokens} " + "filler " * 40},
        )
    for index in range(6):
        record = _session([SessionEvent("0", "user", f"{tokens} " * 4)])
        record = SessionRecord(
            harness=record.harness,
            external_id=f"conversation-{index}",
            user_id=record.user_id,
            agent=record.agent,
            workspace=record.workspace,
            started_at=record.started_at,
            updated_at=record.updated_at,
            events=record.events,
            metadata=record.metadata,
        )
        store.ingest_session(record)

    hits = store.search(tokens)

    assert [hit["page_type"] for hit in hits] == [
        "concept",
        "concept",
        "concept",
        "session",
        "session",
    ]
    assert [hit["path"] for hit in hits[:3]] == [
        "topics/lakebase-0",
        "topics/lakebase-1",
        "topics/lakebase-2",
    ]


def test_session_reimport_is_idempotent_and_changed_events_get_history(store: PostgresStore):
    initial = _session(
        [
            SessionEvent("0", "user", "question"),
            SessionEvent("1", "assistant", "first answer"),
        ]
    )
    first = store.ingest_session(initial)
    second = store.ingest_session(initial)
    changed = store.ingest_session(
        _session(
            [
                SessionEvent("0", "user", "question"),
                SessionEvent("1", "assistant", "corrected answer"),
                SessionEvent("2", "tool_result", "new result"),
            ]
        )
    )

    assert (first.created_events, first.updated_events, first.unchanged_events) == (2, 0, 0)
    assert (second.created_events, second.updated_events, second.unchanged_events) == (0, 0, 2)
    assert (changed.created_events, changed.updated_events, changed.unchanged_events) == (1, 1, 1)
    assert store.session_event_versions("omnigent", "conversation-1", "1") == 2
    assert store.outbox_count() == 4


def test_25mb_tool_result_round_trips_and_searches_without_tsvector_limit(store: PostgresStore):
    marker = "WIKIBRICKS_UNIQUE_LONG_SESSION_MARKER"
    content = (("0123456789abcdef" * 1024) + "\n\n") * 1600 + marker
    assert len(content.encode("utf-8")) >= 25 * 1024 * 1024
    record = _session([SessionEvent("large", "tool_result", content)])

    store.ingest_session(record)
    restored = store.read_session_events("omnigent", "conversation-1")
    hits = store.search(marker)

    assert restored[0].content == content
    assert hits[0]["path"].startswith("omnigent-sessions/")
    with store.connection() as conn:
        largest = conn.execute(
            "SELECT max(end_offset - start_offset) FROM session_search_chunks"
        ).fetchone()[0]
    assert largest <= MAX_SEARCH_CHUNK_BYTES


def test_concurrent_migrations_and_session_writes_are_safe(postgres_url: str):
    stores = [PostgresStore(postgres_url), PostgresStore(postgres_url)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda item: item.migrate(), stores))
    stores[0].clear_all()

    records = [
        SessionRecord(
            harness="generic",
            external_id=f"session-{index}",
            user_id="u",
            events=[SessionEvent("0", "user", f"question {index}")],
        )
        for index in range(2)
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda pair: pair[0].ingest_session(pair[1]), zip(stores, records)))

    assert len(stores[0].list_pages()) == 2
    assert stores[0].outbox_count() == 2


def test_search_indexes_are_queryable_by_postgresql_planner(store: PostgresStore):
    store.write_page(
        "topics/indexed-lakebase",
        "Indexed Lakebase",
        {"summary": "searchable", "body": "distinctive archive phrase"},
    )
    with store.connection() as conn:
        conn.execute("SET enable_seqscan = off")
        fts_plan = "\n".join(
            row[0]
            for row in conn.execute(
                "EXPLAIN SELECT * FROM page_search_chunks "
                "WHERE search_vector @@ websearch_to_tsquery('simple', 'distinctive archive')"
            )
        )
        trigram_plan = "\n".join(
            row[0]
            for row in conn.execute(
                "EXPLAIN SELECT * FROM pages WHERE path LIKE '%indexed-lakebase%'"
            )
        )

    assert "page_search_chunks_vector_idx" in fts_plan
    assert "pages_path_trgm_idx" in trigram_plan


@pytest.mark.parametrize(
    "bad_path",
    [
        "/topics/leading-slash",
        "topics/../escape",
        "../escape",
        "topics/..",
        "topics/.",
        "topics//double",
        "no-slash",
    ],
)
def test_postgres_write_page_rejects_invalid_paths(store: PostgresStore, bad_path: str):
    with pytest.raises(ValueError):
        store.write_page(bad_path, "Bad", {"summary": "s", "body": "b"})


def test_postgres_list_pages_escapes_underscore_wildcard_in_prefix(store: PostgresStore):
    store.write_page("a_b/one", "One", {"summary": "s", "body": "b"})
    store.write_page("axb/two", "Two", {"summary": "s", "body": "b"})

    listed = store.list_pages("a_b/")
    assert [row["path"] for row in listed] == ["a_b/one"]


def test_postgres_read_page_exposes_links_and_commit_edges_upgrades_confidence(
    store: PostgresStore,
):
    store.write_page("topics/a", "Alpha", {"summary": "a", "body": "alpha"})
    store.write_page("topics/b", "Beta", {"summary": "b", "body": "beta"})
    store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related", "origin": "manual"}]
    )
    store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related", "origin": "mention"}]
    )

    page_a = store.read_page("topics/a")
    page_b = store.read_page("topics/b")
    assert page_a is not None and page_b is not None
    assert page_a["outgoing_links"] == [
        {
            "path": "topics/b",
            "title": "Beta",
            "link_type": "related",
            "origin": "manual",
            "metadata": {"confidence": 1.0, "also_seen": ["mention"]},
        }
    ]
    assert page_a["incoming_links"] == []
    assert page_b["incoming_links"] == [
        {
            "path": "topics/a",
            "title": "Alpha",
            "link_type": "related",
            "origin": "manual",
            "metadata": {"confidence": 1.0, "also_seen": ["mention"]},
        }
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"confidence": -0.1},
        {"confidence": 1.2},
        {"confidence": True},
        {"half_life_days": 0},
        {"half_life_days": -5},
        {"verified_at": "invalid-date"},
    ],
)
def test_postgres_write_page_validates_trust_metadata(store: PostgresStore, kwargs: dict):
    with pytest.raises(ValueError):
        store.write_page("topics/bad-trust", "Bad Trust", {"summary": "s", "body": "b"}, **kwargs)


def test_postgres_read_page_decay_no_decay_and_verification_reset(store: PostgresStore):
    store.write_page(
        "topics/pg-decay",
        "PG Decay",
        {"summary": "s", "body": "b"},
        confidence=0.8,
        half_life_days=30,
        verified_at="2026-01-01T00:00:00Z",
    )
    store.write_page(
        "topics/pg-evergreen",
        "PG Evergreen",
        {"summary": "s", "body": "b"},
        confidence=0.9,
        half_life_days=10,
        verified_at="2025-01-01T00:00:00Z",
        tags=["evergreen"],
    )

    at_start = store.read_page("topics/pg-decay", as_of="2026-01-01T00:00:00Z")
    at_half = store.read_page("topics/pg-decay", as_of="2026-01-31T00:00:00Z")
    at_double = store.read_page("topics/pg-decay", as_of="2026-03-02T00:00:00Z")
    evergreen = store.read_page("topics/pg-evergreen", as_of="2026-03-02T00:00:00Z")

    assert at_start is not None and at_half is not None and at_double is not None
    assert evergreen is not None
    assert at_start["effective_confidence"] == 0.8
    assert at_start["stale"] is False
    assert at_half["effective_confidence"] == 0.4
    assert at_half["stale"] is True
    assert at_double["effective_confidence"] == 0.2
    assert at_double["stale"] is True
    assert evergreen["effective_confidence"] == 0.9
    assert evergreen["stale"] is False

    # Updating body without trust kwargs preserves existing trust & verified_at.
    store.write_page("topics/pg-decay", "PG Decay", {"summary": "s2", "body": "b2"})
    preserved = store.read_page("topics/pg-decay", as_of="2026-03-02T00:00:00Z")
    assert preserved is not None
    assert preserved["verified_at"] == "2026-01-01T00:00:00Z"
    assert preserved["effective_confidence"] == 0.2

    # Verification reset restores effective confidence.
    store.write_page(
        "topics/pg-decay",
        "PG Decay",
        {"summary": "s2", "body": "b2"},
        verified_at="2026-03-02T00:00:00Z",
    )
    reset = store.read_page("topics/pg-decay", as_of="2026-03-02T00:00:00Z")
    assert reset is not None
    assert reset["confidence"] == 0.8
    assert reset["age_days"] == 0.0
    assert reset["effective_confidence"] == 0.8
    assert reset["stale"] is False

    store.ingest_session(_session([SessionEvent("0", "user", "pg session")]))
    session_page = store.read_page("omnigent-sessions/u/2026/08/30/conversation-1")
    assert session_page is not None
    assert "effective_confidence" not in session_page


def test_postgres_search_annotates_and_reranks_by_freshness(store: PostgresStore):
    store.write_page(
        "topics/pg-stale",
        "Pgtrustmarker Reference",
        {"summary": "pgtrustmarker", "body": ("pgtrustmarker details " * 8).strip()},
        confidence=1.0,
        half_life_days=10,
        verified_at="2026-01-01T00:00:00Z",
    )
    store.write_page(
        "topics/pg-fresh",
        "Fresh Note",
        {"summary": "note", "body": "pgtrustmarker appears here"},
        confidence=1.0,
        half_life_days=10,
        verified_at="2026-03-01T00:00:00Z",
    )
    store.ingest_session(_session([SessionEvent("0", "user", "pgtrustmarker session")]))

    as_of = "2026-03-02T00:00:00Z"
    annotated = store.search("pgtrustmarker", num_results=5, as_of=as_of)
    assert [hit["path"] for hit in annotated[:2]] == ["topics/pg-stale", "topics/pg-fresh"]
    assert annotated[0]["stale"] is True
    assert annotated[1]["stale"] is False
    assert annotated[-1]["page_type"] == "session"
    assert "effective_confidence" not in annotated[-1]

    reranked = store.search("pgtrustmarker", num_results=5, freshness="rerank", as_of=as_of)
    assert [hit["path"] for hit in reranked[:2]] == ["topics/pg-fresh", "topics/pg-stale"]
    assert reranked[-1]["page_type"] == "session"
    assert "effective_confidence" not in reranked[-1]

    raw = store.search("pgtrustmarker", num_results=5, freshness=None, as_of=as_of)
    assert [hit["path"] for hit in raw[:2]] == ["topics/pg-stale", "topics/pg-fresh"]


def test_postgres_guarded_expected_version_and_scoped_search(store: PostgresStore):
    from wikibricks.projects import register_project
    from wikibricks.storage.content import VersionConflictError

    register_project(store, project_key="pg-a", label="PG A", topic_path="topics/pg-a")
    register_project(store, project_key="pg-b", label="PG B", topic_path="topics/pg-b")

    msg1 = store.write_page(
        "projects/pg-a/handoff",
        "PG A handoff",
        {"summary": "done", "body": "## Next action\nVerify"},
        tags=["handoff", "project:pg-a"],
        expected_version=0,
    )
    assert msg1.startswith("Wrote wiki page:")
    replay = store.write_page(
        "projects/pg-a/handoff",
        "PG A handoff",
        {"summary": "done", "body": "## Next action\nVerify"},
        tags=["handoff", "project:pg-a"],
        expected_version=0,
    )
    assert replay.startswith("Wiki page unchanged:")
    with pytest.raises(VersionConflictError):
        store.write_page(
            "projects/pg-a/handoff",
            "PG A handoff",
            {"summary": "divergent", "body": "## Next action\nOther"},
            tags=["handoff", "project:pg-a"],
            expected_version=0,
        )

    store.write_page(
        "topics/pg-b",
        "PG B",
        {"summary": "done", "body": "Verify foreign"},
        tags=["project:pg-b"],
    )
    scoped = store.search("Verify", num_results=5, project="pg-a")
    assert [hit["path"] for hit in scoped] == ["projects/pg-a/handoff"]
