from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.storage.content import MAX_SEARCH_CHUNK_BYTES
from wikibricks.storage.search import select_hits
from wikibricks.storage.sqlite_store import SQLiteStore


@pytest.fixture
def store(tmp_path: Path) -> SQLiteStore:
    result = SQLiteStore(tmp_path / "memory.db")
    result.migrate()
    return result


def test_sqlite_defaults_and_migrations_are_idempotent(tmp_path: Path):
    store = SQLiteStore(tmp_path / "memory.db")
    store.migrate()
    with store.connection() as conn:
        first_migration_count = conn.execute(
            "SELECT count(*) FROM schema_migrations"
        ).fetchone()[0]
    store.migrate()

    with store.connection() as conn:
        pragmas = (
            conn.execute("PRAGMA journal_mode").fetchone()[0],
            conn.execute("PRAGMA foreign_keys").fetchone()[0],
            conn.execute("PRAGMA busy_timeout").fetchone()[0],
        )
        migrations = conn.execute(
            "SELECT count(*) FROM schema_migrations"
        ).fetchone()[0]

    assert pragmas == ("wal", 1, 5000)
    assert migrations == first_migration_count
    assert migrations >= 1


def test_page_history_and_outbox_commit_atomically(store: SQLiteStore):
    store.write_page(
        "topics/sqlite",
        "SQLite",
        {"summary": "one", "body": "alpha"},
    )
    store.write_page(
        "topics/sqlite",
        "SQLite",
        {"summary": "two", "body": "beta"},
    )

    assert [row["version"] for row in store.history("topics/sqlite")] == [2, 1]
    assert store.outbox_count() == 2


def _session(events: list[SessionEvent], *, external_id: str = "conversation-1"):
    return SessionRecord(
        harness="omnigent",
        external_id=external_id,
        user_id="philipp",
        agent="codex",
        workspace="/tmp/project",
        events=events,
        metadata={"title": "Shared memory"},
    )


def test_session_reimport_is_idempotent_and_corrections_create_versions(
    store: SQLiteStore,
):
    initial = _session(
        [
            SessionEvent("user-1", "user", "question"),
            SessionEvent("assistant-1", "assistant", "first answer"),
        ]
    )
    first = store.ingest_session(initial)
    second = store.ingest_session(initial)
    changed = store.ingest_session(
        _session(
            [
                SessionEvent("user-1", "user", "question"),
                SessionEvent("assistant-1", "assistant", "corrected answer"),
                SessionEvent("tool-1", "tool_result", "new result"),
            ]
        )
    )

    assert (first.created_events, first.updated_events, first.unchanged_events) == (
        2,
        0,
        0,
    )
    assert (second.created_events, second.updated_events, second.unchanged_events) == (
        0,
        0,
        2,
    )
    assert (changed.created_events, changed.updated_events, changed.unchanged_events) == (
        1,
        1,
        1,
    )
    assert store.session_event_versions("omnigent", "conversation-1", "assistant-1") == 2


def test_25mb_session_event_round_trips_and_searches(store: SQLiteStore):
    marker = "WIKIBRICKS_UNIQUE_LONG_SESSION_MARKER"
    content = ("0123456789abcdef" * 1638400) + marker
    assert len(content.encode()) >= 25 * 1024 * 1024

    store.ingest_session(_session([SessionEvent("large", "tool_result", content)]))

    assert store.read_session_events("omnigent", "conversation-1")[0].content == content
    assert store.search(marker)[0]["path"].startswith("omnigent-sessions/")
    with store.connection() as conn:
        largest = conn.execute(
            "SELECT max(length(CAST(chunk_text AS BLOB))) FROM session_search_chunks"
        ).fetchone()[0]
    assert largest <= MAX_SEARCH_CHUNK_BYTES


def test_two_store_instances_write_without_duplicate_versions(tmp_path: Path):
    path = tmp_path / "concurrent.db"
    stores = [SQLiteStore(path), SQLiteStore(path)]
    stores[0].migrate()
    records = [
        _session(
            [SessionEvent("user-1", "user", f"question {index}")],
            external_id=f"conversation-{index}",
        )
        for index in range(2)
    ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda pair: pair[0].ingest_session(pair[1]), zip(stores, records)))

    assert len(stores[0].list_pages()) == 2
    assert stores[0].outbox_count() == 2


def test_only_one_process_holds_the_background_lease(store: SQLiteStore):
    assert store.acquire_lease("maintenance", "worker-a", 60, now=100)
    assert not store.acquire_lease("maintenance", "worker-b", 60, now=101)
    assert not store.release_lease("maintenance", "worker-b")
    assert not store.acquire_lease("maintenance", "worker-b", 60, now=102)
    assert store.release_lease("maintenance", "worker-a")
    assert store.acquire_lease("maintenance", "worker-b", 60, now=103)
    assert store.acquire_lease("maintenance", "worker-c", 60, now=164)


@pytest.mark.parametrize(
    ("pages", "sessions", "expected", "num_results"),
    [
        ([6, 1, 2, 3, 4, 5], [6, 7, 8, 9, 10, 11], ["p6", "p1", "p2", "s6", "s7"], 5),
        ([1], [6, 7, 8, 9, 10, 11], ["p1", "s6", "s7", "s8", "s9"], 5),
        ([], [6, 7, 8, 9, 10, 11], ["s6", "s7", "s8", "s9", "s10"], 5),
        ([6, 1, 2, 3, 4, 5], [], ["p6", "p1", "p2", "p3", "p4"], 5),
        ([1, 2], [3], ["p1"], 1),
    ],
)
def test_select_hits_returns_pages_first_then_sessions(
    pages: list[int],
    sessions: list[int],
    expected: list[str],
    num_results: int,
):
    hits = [{"path": f"p{path}", "page_type": "page"} for path in pages]
    hits += [{"path": f"s{path}", "page_type": "session"} for path in sessions]

    selected = select_hits(hits, num_results)

    assert [hit["path"] for hit in selected] == expected


def test_search_ranks_full_matches_above_a_single_token_distractor(
    store: SQLiteStore,
):
    relevant = {
        "body": (
            "Lakebase remote maintenance staging is the active operational topic. "
            * 8
        ).strip()
    }
    store.write_page("topics/lakebase-maintenance", "Lakebase maintenance", relevant)
    store.write_page(
        "synthesis/agent-atlas",
        "Agent atlas",
        {"body": "staging " + "unrelated atlas details " * 100},
    )
    store.ingest_session(
        _session(
            [
                SessionEvent("0", "user", "Question about lakebase remote maintenance staging"),
                SessionEvent("1", "assistant", "Lakebase remote maintenance staging is ready."),
            ],
            external_id="matching-session",
        )
    )

    hits = store.search("lakebase remote maintenance staging")
    paths = [hit["path"] for hit in hits]

    assert paths.index("topics/lakebase-maintenance") == 0
    session_paths = [path for path in paths if path.startswith("omnigent-sessions/")]
    assert len(session_paths) == 1
    assert all(path.startswith("topics/") or path.startswith("synthesis/") for path in paths[:2])
    assert paths[2:] == session_paths
    page_scores = [hit["score"] for hit in hits[:2]]
    assert all(isinstance(score, float) and 0 <= score <= 1 for score in page_scores)
    assert all(left > right for left, right in zip(page_scores, page_scores[1:]))


def test_search_keeps_weak_page_matches_before_strong_sessions(store: SQLiteStore):
    tokens = "lakebase remote maintenance staging"
    for index in range(3):
        store.write_page(
            f"topics/lakebase-{index}",
            f"Lakebase page {index}",
            {"body": "filler " * 40 + "lakebase " + "filler " * 40},
        )
    for index in range(6):
        store.ingest_session(
            _session(
                [SessionEvent("0", "user", f"{tokens} " * 4)],
                external_id=f"session-{index}",
            )
        )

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
    page_scores = [hit["score"] for hit in hits[:3]]
    session_scores = [hit["score"] for hit in hits[3:]]
    assert all(left >= right for left, right in zip(page_scores, page_scores[1:]))
    assert all(left >= right for left, right in zip(session_scores, session_scores[1:]))


def test_search_scores_exact_paths_and_bounded_snippets(store: SQLiteStore):
    store.write_page(
        "topics/lakebase-maintenance",
        "Lakebase maintenance",
        {"body": "A long introduction follows. " * 40 + "Maintenance is described here."},
    )

    exact = store.search("topics/lakebase-maintenance")
    snippet_hits = store.search("MAINTENANCE")

    assert exact[0]["path"] == "topics/lakebase-maintenance"
    assert exact[0]["score"] == 1.0
    assert all(0 <= hit["score"] <= 1 for hit in snippet_hits)
    assert len(snippet_hits[0]["snippet"]) <= 300
    assert "maintenance" in snippet_hits[0]["snippet"].lower()
    assert all("content_text" not in hit for hit in exact + snippet_hits)


def test_search_returns_one_session_for_multiple_event_versions(store: SQLiteStore):
    record = _session([SessionEvent("0", "user", "lakebase maintenance question")])
    store.ingest_session(record)
    store.ingest_session(
        _session(
            [
                SessionEvent("0", "user", "lakebase maintenance question"),
                SessionEvent("1", "assistant", "lakebase maintenance answer"),
            ]
        )
    )

    hits = store.search("lakebase maintenance")

    assert [hit["path"] for hit in hits if hit["page_type"] == "session"] == [
        "omnigent-sessions/philipp/1970/01/01/conversation-1"
    ]


def test_search_keeps_a_title_match_when_many_sessions_rank_higher_in_fts(
    store: SQLiteStore,
):
    # The title boost is applied after the SQL candidate limit, so the page must
    # survive that limit even though every session has a stronger raw bm25.
    store.write_page(
        "topics/lakebase-maintenance",
        "Lakebase remote maintenance staging",
        {"body": "Weekly job. " * 50 + "lakebase remote maintenance staging"},
    )
    for index in range(20):
        store.ingest_session(
            _session(
                [SessionEvent("0", "user", "lakebase remote maintenance staging " * 3)],
                external_id=f"session-{index}",
            )
        )

    hits = store.search("lakebase remote maintenance staging", num_results=2)

    assert hits[0]["path"] == "topics/lakebase-maintenance"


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
def test_sqlite_write_page_in_connection_rejects_invalid_paths(
    store: SQLiteStore,
    bad_path: str,
):
    with pytest.raises(ValueError):
        store.write_page(bad_path, "Bad", {"summary": "s", "body": "b"})

    with store.connection(write=True) as conn:
        with pytest.raises(ValueError):
            store.write_page_in_connection(
                conn,
                bad_path,
                "Bad",
                {"summary": "s", "body": "b"},
                page_type="concept",
                created_by="agent",
                tags=[],
                source_ids=None,
                parent_id=None,
                chunk_index=None,
                content_text="s b",
            )


def test_search_matches_page_title_path_tokens_and_tags_without_body_match(
    store: SQLiteStore,
):
    store.write_page(
        "topics/photon-engine",
        "Photon Vectorized Engine",
        {"summary": "Fast execution.", "body": "Runs native C++ code."},
        tags=["sql-runtime"],
    )

    assert store.search("Photon")[0]["path"] == "topics/photon-engine"
    assert store.search("Vectorized Engine")[0]["path"] == "topics/photon-engine"
    assert store.search("photon-engine")[0]["path"] == "topics/photon-engine"
    assert store.search("sql-runtime")[0]["path"] == "topics/photon-engine"


def test_list_pages_escapes_underscore_wildcard_in_prefix(store: SQLiteStore):
    store.write_page("a_b/one", "One", {"summary": "s", "body": "b"})
    store.write_page("axb/two", "Two", {"summary": "s", "body": "b"})

    listed = store.list_pages("a_b/")
    assert [row["path"] for row in listed] == ["a_b/one"]


def test_read_page_exposes_active_outgoing_and_incoming_links(store: SQLiteStore):
    store.write_page("topics/a", "Alpha", {"summary": "a", "body": "alpha"})
    store.write_page("topics/b", "Beta", {"summary": "b", "body": "beta"})
    store.write_page("topics/c", "Gamma", {"summary": "c", "body": "gamma"})
    store.write_page("topics/dead", "Dead", {"summary": "d", "body": "dead"})
    store.commit_edges(
        [
            {
                "source_path": "topics/a",
                "target_path": "topics/b",
                "link_type": "extends",
                "origin": "manual",
            },
            {
                "source_path": "topics/c",
                "target_path": "topics/a",
                "link_type": "cites",
                "origin": "extracted",
            },
            {
                "source_path": "topics/a",
                "target_path": "topics/dead",
                "link_type": "related",
                "origin": "manual",
            },
        ]
    )
    with store.connection(write=True) as conn:
        conn.execute("UPDATE pages SET status = 'superseded' WHERE path = 'topics/dead'")

    page_a = store.read_page("topics/a")
    assert page_a is not None
    assert page_a["outgoing_links"] == [
        {
            "path": "topics/b",
            "title": "Beta",
            "link_type": "extends",
            "origin": "manual",
            "metadata": {"confidence": 1.0},
        }
    ]
    assert page_a["incoming_links"] == [
        {
            "path": "topics/c",
            "title": "Gamma",
            "link_type": "cites",
            "origin": "extracted",
            "metadata": {"confidence": 1.0},
        }
    ]

    store.ingest_session(_session([SessionEvent("0", "user", "hello")]))
    session_page = store.read_page("omnigent-sessions/philipp/1970/01/01/conversation-1")
    assert session_page is not None
    assert "outgoing_links" not in session_page
    assert "incoming_links" not in session_page


def test_graph_neighbors_bounded_bfs_and_hub_degree_capping(store: SQLiteStore):
    store.write_page("topics/start", "Start", {"summary": "s", "body": "start"})
    store.write_page("topics/mid", "Mid", {"summary": "m", "body": "mid"})
    store.write_page("topics/hop2", "Hop 2", {"summary": "h2", "body": "hop2"})
    store.write_page("topics/hop3", "Hop 3", {"summary": "h3", "body": "hop3"})
    store.write_page("topics/hub", "Mega Hub", {"summary": "hub", "body": "hub"})
    edges = [
        {"source_path": "topics/start", "target_path": "topics/mid", "link_type": "extends"},
        {"source_path": "topics/mid", "target_path": "topics/hop2", "link_type": "extends"},
        {"source_path": "topics/hop2", "target_path": "topics/hop3", "link_type": "extends"},
        {"source_path": "topics/start", "target_path": "topics/hub", "link_type": "related"},
    ]
    for idx in range(22):
        leaf = f"topics/leaf-{idx:02d}"
        store.write_page(leaf, f"Leaf {idx}", {"summary": "l", "body": "leaf"})
        edges.append({"source_path": "topics/hub", "target_path": leaf, "link_type": "related"})
    store.commit_edges(edges)

    with pytest.raises(ValueError):
        store.graph_neighbors("topics/start", depth=0)
    with pytest.raises(ValueError):
        store.graph_neighbors("topics/start", depth=4)

    depth1 = store.graph_neighbors("topics/start", depth=1)
    assert [n["path"] for n in depth1] == ["topics/hub", "topics/mid"]
    assert all("hop" not in n and "via_path" not in n for n in depth1)

    depth2 = store.graph_neighbors("topics/start", depth=2)
    by_path = {n["path"]: n for n in depth2}
    assert by_path["topics/mid"]["hop"] == 1
    assert by_path["topics/mid"]["via_path"] == "topics/start"
    assert by_path["topics/hub"]["hop"] == 1
    assert by_path["topics/hub"]["via_path"] == "topics/start"
    assert by_path["topics/hop2"]["hop"] == 2
    assert by_path["topics/hop2"]["via_path"] == "topics/mid"
    # Hub has out-degree 22 > max(20, p95_degree), so none of its leaves are expanded.
    assert not any(p.startswith("topics/leaf-") for p in by_path)
    assert "topics/hop3" not in by_path

    depth3 = store.graph_neighbors("topics/start", depth=3, link_types=["extends"])
    assert [(n["path"], n["hop"], n["via_path"]) for n in depth3] == [
        ("topics/mid", 1, "topics/start"),
        ("topics/hop2", 2, "topics/mid"),
        ("topics/hop3", 3, "topics/hop2"),
    ]


def test_commit_edges_upgrades_confidence_and_tracks_also_seen(store: SQLiteStore):
    store.write_page("topics/a", "Alpha", {"summary": "a", "body": "a"})
    store.write_page("topics/b", "Beta", {"summary": "b", "body": "b"})

    # 1. Start with manual (default 1.0), then attempt downgrade with mention (0.65) and curation (0.85).
    store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related", "origin": "manual"}]
    )
    store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related", "origin": "mention"}]
    )
    store.commit_edges(
        [{"source_path": "topics/a", "target_path": "topics/b", "link_type": "related", "origin": "curation"}]
    )

    edge = store.graph_neighbors("topics/a", link_types=["related"])[0]
    assert edge["origin"] == "manual"
    assert edge["metadata"]["confidence"] == 1.0
    assert edge["metadata"]["also_seen"] == ["curation", "mention"]

    # 2. Start with mention (0.65), then upgrade with extracted (1.0).
    store.commit_edges(
        [{"source_path": "topics/b", "target_path": "topics/a", "link_type": "mentions", "origin": "mention"}]
    )
    store.commit_edges(
        [{"source_path": "topics/b", "target_path": "topics/a", "link_type": "mentions", "origin": "extracted"}]
    )
    upgraded = store.graph_neighbors("topics/b", link_types=["mentions"])[0]
    assert upgraded["origin"] == "extracted"
    assert upgraded["metadata"]["confidence"] == 1.0
    assert upgraded["metadata"]["also_seen"] == ["mention"]


def test_search_surfaces_contradictions_and_expands_high_signal_neighbors(store: SQLiteStore):
    store.write_page(
        "topics/anchor",
        "Anchor Topic",
        {"summary": "uniqueanchorword", "body": "uniqueanchorword core specification"},
    )
    store.write_page(
        "topics/rival",
        "Rival Claim",
        {"summary": "contradicts anchor", "body": "conflicting benchmark numbers"},
    )
    store.write_page(
        "topics/ext",
        "Extension Spec",
        {"summary": "extends anchor", "body": "detailed extension"},
    )
    store.write_page(
        "topics/weak-neighbor",
        "Weak Mention",
        {"summary": "weak", "body": "weak link target"},
    )
    store.commit_edges(
        [
            {
                "source_path": "topics/rival",
                "target_path": "topics/anchor",
                "link_type": "contradicts",
                "origin": "manual",
            },
            {
                "source_path": "topics/anchor",
                "target_path": "topics/ext",
                "link_type": "extends",
                "origin": "curation",
            },
            {
                "source_path": "topics/anchor",
                "target_path": "topics/weak-neighbor",
                "link_type": "related",
                "origin": "mention",
            },
        ]
    )
    store.ingest_session(
        _session(
            [SessionEvent("0", "user", "uniqueanchorword session note")],
            external_id="anchor-session",
        )
    )

    hits = store.search("uniqueanchorword", k=4)
    by_path = {hit["path"]: hit for hit in hits}

    assert hits[0]["path"] == "topics/anchor"
    assert hits[0]["contradicted_by"] == ["topics/rival"]
    assert "topics/rival" in by_path
    assert "topics/ext" in by_path
    assert "topics/weak-neighbor" not in by_path
    assert by_path["topics/rival"]["expanded_from"] == "topics/anchor"
    assert by_path["topics/rival"]["score"] == round(hits[0]["score"] * 0.85, 6)
    assert by_path["topics/rival"]["contradicted_by"] == ["topics/anchor"]
    assert by_path["topics/ext"]["expanded_from"] == "topics/anchor"
    assert by_path["topics/ext"]["score"] == round(hits[0]["score"] * 0.85, 6)
    assert "contradicted_by" not in by_path["topics/ext"]
    # Remaining slot (4 - 3 = 1) filled with session hit
    assert hits[-1]["page_type"] == "session"
