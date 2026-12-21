from __future__ import annotations

import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.storage.sqlite_store import SQLiteStore


def test_markdown_renders_structure_and_escapes_markup():
    from wikibricks.browse import render_markdown

    html = render_markdown(
        "# Title\n\n## Key points\n\n- **Lakebase** chosen\n  - owner: data team\n1. first\n\n"
        "| Area | State |\n|---|---|\n| Sync | `done` |\n\n"
        "```\n<b>code</b>\n```\n\n"
        "<script>alert(1)</script> see [docs](https://docs.databricks.com), [[topics/contoso]], "
        "[bad](javascript:alert(1)) and [page](synthesis/plan)."
    )

    assert "<h1>Title</h1>" in html and "<h2>Key points</h2>" in html
    assert "<li><strong>Lakebase</strong> chosen<ul><li>owner: data team</li></ul></li>" in html
    assert "<ol><li>first</li></ol>" in html
    assert "<th>Area</th>" in html and "<td><code>done</code></td>" in html
    assert "<pre><code>&lt;b&gt;code&lt;/b&gt;</code></pre>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert '<a href="https://docs.databricks.com">docs</a>' in html
    assert '<a href="/page/topics/contoso">topics/contoso</a>' in html
    assert '<a href="/page/synthesis/plan">page</a>' in html
    assert "javascript:" not in html.replace("[bad](javascript:alert(1))", "")


def _store(tmp_path: Path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "wikibricks.db")
    store.migrate()
    store.write_page(
        "topics/contoso",
        "Contoso",
        {
            "summary": "Contoso chose Lakebase.",
            "body": "# Contoso\n\n## Key points\n\n- Lakebase\n\n<script>x</script>",
        },
        page_type="entity",
    )
    store.write_page("synthesis/plan", "Plan", {"summary": "The plan.", "body": "Builds on [[topics/contoso]]."})
    store.commit_edges(
        [{"source_path": "synthesis/plan", "target_path": "topics/contoso", "link_type": "related"}]
    )
    store.ingest_session(
        SessionRecord(
            harness="meeting-notes",
            external_id="contoso-sync",
            user_id="u",
            metadata={"title": "Contoso weekly sync"},
            events=[
                SessionEvent("0", "user", "Contoso migration status"),
                SessionEvent("1", "tool_result", "raw tool output"),
            ],
        )
    )
    return store


def test_browse_shows_digest_search_pages_and_sessions_read_only(tmp_path: Path):
    from wikibricks.browse import route

    store = _store(tmp_path)
    session_path = store.list_pages("meeting-notes")[0]["path"]
    # Reads succeed while another process holds the write lock.
    with store.connection(write=True):
        status, home = route(store.database_path, "/", {})
        search = route(store.database_path, "/search", {"q": ["Contoso"]})[1]
        with_sessions = route(store.database_path, "/search", {"q": ["Contoso"], "sessions": ["1"]})[1]
        page = route(store.database_path, "/page/topics/contoso", {})[1]
        session = route(store.database_path, f"/page/{session_path}", {})[1]
        missing = route(store.database_path, "/page/topics/none", {})[0]

    assert status == 200
    assert "Contoso chose Lakebase." in home and 'href="/page/topics/contoso"' in home
    assert "Contoso weekly sync" in home
    assert 'href="/page/topics/contoso"' in search and session_path not in search
    assert "Contoso chose Lakebase." in search and "Key points" not in search  # the card, not a snippet
    assert session_path in with_sessions
    assert "<h2>Key points</h2>" in page and "<script>" not in page
    assert page.count("<h1>") == 1  # the body's own title line is not repeated
    assert 'href="/page/synthesis/plan"' in page  # backlink
    assert "Contoso migration status" in session and "raw tool output" not in session
    assert missing == 404


def test_browser_serves_localhost_only_with_a_strict_policy(tmp_path: Path):
    from wikibricks.browse import make_server

    store = _store(tmp_path)
    server = make_server(store.database_path, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"{base}/page/topics/contoso") as response:
            assert response.status == 200
            assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")
        with pytest.raises(HTTPError) as rejected:
            opener.open(Request(f"{base}/", headers={"Host": "attacker.example"}))
        assert rejected.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_cli_browse_serves_the_local_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from wikibricks import browse, cli

    calls = []
    monkeypatch.setattr(browse, "serve", lambda path, **options: calls.append((path, options)))

    assert cli.main(["--database-path", str(tmp_path / "w.db"), "browse", "--port", "9000"]) == 0
    assert calls == [(tmp_path / "w.db", {"host": "127.0.0.1", "port": 9000})]


def _graph_store(tmp_path: Path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "graph.db")
    store.migrate()
    pages = [
        ("topics/alpha", "Alpha Hub", "Main alpha hub."),
        ("topics/alpha-one", "Alpha One", "First alpha detail."),
        ("topics/alpha-two", "Alpha Two", "Second alpha detail."),
        ("topics/beta", "Beta Hub", "Main beta hub."),
        ("topics/beta-one", "Beta One", "First beta detail."),
        ("topics/beta-two", "Beta Two", "Second beta detail."),
        ("topics/bridge", "Bridge Topic", "Connects alpha and beta."),
        ("topics/lakebase-sync", "Lakebase Sync", "Sync notes."),
        ("topics/lakebase-syncs", "Lakebase Syncs", "Duplicate sync notes."),
        ("topics/conflict", "Conflicting Claim", "Contradicts Alpha Hub."),
    ]
    for path, title, summary in pages:
        store.write_page(path, title, {"summary": summary, "body": summary}, page_type="entity")
    edges = [
        ("topics/alpha", "topics/alpha-one", "extends", "manual"),
        ("topics/alpha", "topics/alpha-two", "cites", "mention"),
        ("topics/alpha-one", "topics/alpha-two", "related", "manual"),
        ("topics/beta", "topics/beta-one", "extends", "manual"),
        ("topics/beta", "topics/beta-two", "extends", "manual"),
        ("topics/beta-one", "topics/beta-two", "related", "manual"),
        ("topics/bridge", "topics/alpha", "related", "local-curator"),
        ("topics/bridge", "topics/beta", "related", "local-curator"),
        ("topics/conflict", "topics/alpha", "contradicts", "local-curator"),
    ]
    store.commit_edges(
        [
            {"source_path": src, "target_path": tgt, "link_type": kind, "origin": origin}
            for src, tgt, kind, origin in edges
        ]
    )
    return store


def test_browse_page_renders_link_confidence_tiers_and_contradictions(tmp_path: Path):
    from wikibricks.browse import route

    store = _graph_store(tmp_path)
    status_alpha, alpha_html = route(store.database_path, "/page/topics/alpha", {})
    status_conflict, conflict_html = route(store.database_path, "/page/topics/conflict", {})

    assert status_alpha == 200
    assert status_conflict == 200
    # Header navigation includes /graph link
    assert 'href="/graph"' in alpha_html
    # Link type and confidence tier chips appear on outgoing and incoming links
    assert "extends" in alpha_html and "EXTRACTED" in alpha_html
    assert "cites" in alpha_html and "AMBIGUOUS" in alpha_html
    assert "INFERRED" in alpha_html
    # Contradiction callout appears on both sides of a contradicts edge
    assert "callout" in alpha_html and "contradicts" in alpha_html
    assert 'href="/page/topics/conflict"' in alpha_html
    assert "callout" in conflict_html and 'href="/page/topics/alpha"' in conflict_html


def test_browse_graph_renders_svg_hubs_bridges_clusters_and_near_duplicates(tmp_path: Path):
    from wikibricks.browse import route

    store = _graph_store(tmp_path)
    status, html = route(store.database_path, "/graph", {})

    assert status == 200
    assert "<svg" in html and "</svg>" in html
    assert "Graph overview" in html
    assert "Hub pages" in html and "Alpha Hub" in html
    assert "Bridge pages" in html and "Bridge Topic" in html
    assert "Topic clusters" in html and "cohesion" in html
    assert "Near-duplicate candidates" in html
    assert 'href="/page/topics/lakebase-sync"' in html
    assert 'href="/page/topics/lakebase-syncs"' in html


def test_browse_graph_falls_back_to_pure_python_svg_without_graphviz(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wikibricks import browse

    store = _graph_store(tmp_path)
    monkeypatch.setattr(browse, "_find_dot", lambda: None)

    status, html = browse.route(store.database_path, "/graph", {})

    assert status == 200
    assert "<svg" in html and "</svg>" in html
    assert 'href="/page/topics/alpha"' in html
    assert "Hub pages" in html and "Bridge pages" in html


def test_browse_graph_handles_store_with_no_links(tmp_path: Path):
    from wikibricks.browse import route

    store = SQLiteStore(tmp_path / "empty.db")
    store.migrate()
    store.write_page("topics/solo", "Solo", {"summary": "Alone.", "body": "Alone."})

    status, html = route(store.database_path, "/graph", {})

    assert status == 200
    assert "<svg" in html and "</svg>" in html


def test_today_dashboard_projects_health_and_empty_state(tmp_path: Path):
    from wikibricks.browse import make_server, route
    from wikibricks.client import WikiClient
    from wikibricks.continuity import save_handoff
    from wikibricks.doctor import build_doctor_report
    from wikibricks.projects import register_project

    # 1. Empty initialized DB renders usefully without Omnigent
    empty_db = tmp_path / "empty.db"
    SQLiteStore(empty_db).migrate()
    st_empty, html_empty = route(empty_db, "/", {})
    assert st_empty == 200
    assert "No projects recorded yet" in html_empty
    assert 'href="/digest"' in html_empty
    assert 'href="#main"' in html_empty  # keyboard skip link

    # 2. Populated multi-harness store
    db = tmp_path / "today.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(
        store,
        project_key="example-api",
        label="Example API <unsafe>",
        topic_path="topics/example-api",
        omnigent_server="https://og.example.test",
        omnigent_project_id="og-99",
        workspace_root="/work/example-api",
    )
    client = WikiClient(db)
    save_handoff(
        client,
        project="example-api",
        payload={
            "expected_version": 0,
            "summary": "Schema guard complete",
            "decisions": ["Keep schema backward-compatible"],
            "next_action": "Verify upgrade path",
            "harness": "claude-native",
        },
    )
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="og-c1",
            user_id="dev",
            workspace="/work/example-api",
            started_at="2026-12-20T09:00:00+00:00",
            updated_at="2026-12-20T09:20:00+00:00",
            metadata={"title": "OG Cursor work", "omnigent_harness": "cursor-native"},
            events=[SessionEvent("1", "user", "Check schema")],
        )
    )
    store.ingest_session(
        SessionRecord(
            harness="cursor",
            external_id="cur-1",
            user_id="dev",
            workspace="/work/example-api",
            metadata={"title": "Standalone Cursor work"},
            events=[SessionEvent("1", "user", "Check UI")],
        )
    )
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="unk-1",
            user_id="dev",
            workspace="/tmp",  # generic workspace -> unfiled, missing omnigent_harness -> unknown runtime
            metadata={"title": "Unfiled mystery session"},
            events=[SessionEvent("1", "user", "Quick scratchpad")],
        )
    )

    st_today, today_html = route(db, "/", {})
    assert st_today == 200
    # Continue working & Needs attention come BEFORE aggregate totals
    assert today_html.index("Continue working") < today_html.index("Totals:")
    assert today_html.index("Needs attention") < today_html.index("Totals:")
    # XSS escaping on project label
    assert "&lt;unsafe&gt;" in today_html and "<unsafe>" not in today_html
    # Direct links to project & evidence (<= 2 selections from Today)
    assert 'href="/project/example-api#evidence"' in today_html
    assert "Keep schema backward-compatible" in today_html
    assert "Verify upgrade path" in today_html
    # Distinct session counts by actual runtime (cursor vs cursor-native vs unknown)
    assert "cursor-native" in today_html
    assert "cursor" in today_html
    assert "unknown" in today_html

    # Projects & unfiled discovery
    st_projs, projs_html = route(db, "/projects", {})
    assert st_projs == 200
    assert "Example API" in projs_html
    assert "Unfiled mystery session" in projs_html

    # Project detail matches CLI briefing and provides read-only selectable CLI commands
    st_detail, detail_html = route(db, "/project/example-api", {})
    assert st_detail == 200
    assert "Verify upgrade path" in detail_html
    assert "wikibricks resume --project example-api --continue-with codex-native --confirm" in detail_html
    assert "Show copyable offline briefing" in detail_html
    assert route(db, "/project/nonexistent-project", {})[0] == 404

    # Health page matches build_doctor_report
    doctor = build_doctor_report(db)
    st_health, health_html = route(db, "/health", {})
    assert st_health == 200
    assert f"v{doctor['installed_version']}" in health_html
    assert f"Pending review groups: {doctor['review']['pending_groups']}" in health_html

    # Digest reachable separately
    st_digest, digest_html = route(db, "/digest", {})
    assert st_digest == 200
    assert "Weekly digest" in digest_html

    # POST requests are rejected with 405 and never mutate the DB
    server = make_server(db, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = build_opener(ProxyHandler({}))
    try:
        with pytest.raises(HTTPError) as rejected:
            opener.open(Request(f"{base}/review", data=b"action=approve", method="POST"))
        assert rejected.value.code == 405
    finally:
        server.shutdown()
        server.server_close()


def test_timeline_equal_timestamp_pagination_filters_and_evidence_attribution(tmp_path: Path):
    from wikibricks.browse import route
    from wikibricks.client import WikiClient
    from wikibricks.projects import register_project
    from wikibricks.web_queries import query_timeline

    db = tmp_path / "evidence.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(store, project_key="proj-e", label="Proj E", topic_path="topics/proj-e")

    # Seed 35 sessions with the EXACT SAME UTC timestamp to verify deterministic keyset pagination.
    same_ts = "2026-12-19T12:00:00+00:00"
    for idx in range(35):
        store.ingest_session(
            SessionRecord(
                harness="codex",
                external_id=f"eq-{idx:02d}",
                user_id="dev",
                started_at=same_ts,
                updated_at=same_ts,
                metadata={"title": f"Equal Session {idx:02d}"},
                events=[SessionEvent("1", "user", f"Work item {idx:02d}")],
            )
        )

    # Seed a decision page citing one available session + one pruned/missing source + one inferred link.
    store.write_page(
        "topics/related-inferred",
        "Related Inferred",
        {"summary": "Inferred link target", "body": "Target body"},
    )
    store.write_page(
        "topics/proj-e",
        "Decision Page",
        {"summary": "Adopted deterministic pagination.", "body": "Full rationale."},
        source_ids=["session:eq-00", "session:pruned-gone-999"],
    )
    store.commit_edges(
        [
            {
                "source_path": "topics/proj-e",
                "target_path": "topics/related-inferred",
                "link_type": "related",
                "origin": "local-curator",
            }
        ]
    )
    # Record a search query to confirm search is NEVER treated as authorship evidence.
    WikiClient(db).search("Decision Page search sentinel")

    with store.connection() as conn:
        page1 = query_timeline(conn, event_type="session", page_size=30)
        assert len(page1["items"]) == 30
        assert page1["has_more"] is True
        cur = page1["next_cursor"]
        page2 = query_timeline(
            conn,
            event_type="session",
            before_ts=cur["before_ts"],
            before_type=cur["before_type"],
            before_id=cur["before_id"],
            page_size=30,
        )
        assert len(page2["items"]) == 5
        assert page2["has_more"] is False

    ids_p1 = [item["stable_id"] for item in page1["items"]]
    ids_p2 = [item["stable_id"] for item in page2["items"]]
    assert len(set(ids_p1) & set(ids_p2)) == 0  # Zero repeated rows!
    assert len(set(ids_p1) | set(ids_p2)) == 35  # Zero skipped rows!

    st_tl, tl_html = route(db, "/timeline", {"type": ["session"], "harness": ["codex"]})
    assert st_tl == 200
    assert "Older events" in tl_html
    assert "source time" in tl_html

    # Check 'How did we learn this?' evidence attribution on /page/topics/proj-e
    st_page, page_html = route(db, "/page/topics/proj-e", {})
    assert st_page == 200
    assert "How did we learn this?" in page_html
    assert "[EXPLICIT CITATION]" in page_html
    assert "Equal Session 00" in page_html
    assert "session:pruned-gone-999" in page_html
    assert "[UNAVAILABLE: source pruned or absent]" in page_html
    assert "[INFERRED ASSOCIATION]" in page_html
    assert "Related Inferred" in page_html
    assert "Decision Page search sentinel" not in page_html  # Search never treated as authorship!
    assert "Work item 00" not in page_html  # Raw transcript hidden by default!


def test_focused_graph_bounds_40_nodes_blocks_cross_project_hub_and_preserves_scope(tmp_path: Path):
    from wikibricks.browse import route
    from wikibricks.projects import register_project
    from wikibricks.web_queries import MAX_FOCUSED_GRAPH_NODES, focused_graph_data

    db = tmp_path / "dense_graph.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(store, project_key="proj-a", label="Project A", topic_path="topics/proj-a")
    register_project(store, project_key="proj-b", label="Project B", topic_path="topics/proj-b")

    store.write_page("topics/proj-a", "Proj A Root", {"summary": "Root A", "body": "Root A"})
    store.write_page("topics/proj-b", "Proj B Dense Hub", {"summary": "Hub B", "body": "Hub B"})

    # 55 pages inside Project A + 10 pages inside Project B
    edges = [
        {
            "source_path": "topics/proj-a",
            "target_path": "topics/proj-b",
            "link_type": "related",
            "origin": "manual",
        }
    ]
    for idx in range(55):
        p = f"topics/proj-a/node-{idx:02d}"
        store.write_page(p, f"Proj A Node {idx:02d}", {"summary": f"A{idx}", "body": f"A{idx}"})
        edges.append({"source_path": "topics/proj-a", "target_path": p, "link_type": "extends", "origin": "manual"})
    for idx in range(10):
        p = f"topics/proj-b/secret-{idx:02d}"
        store.write_page(p, f"Proj B Secret {idx:02d}", {"summary": f"B{idx}", "body": f"B{idx}"})
        edges.append({"source_path": "topics/proj-b", "target_path": p, "link_type": "extends", "origin": "manual"})
    store.commit_edges(edges)

    with store.connection() as conn:
        data = focused_graph_data(conn, project="proj-a", focus="topics/proj-a", depth=99)

    assert data["filters"]["depth"] == 2  # Clamped to 1..2
    assert len(data["nodes"]) == MAX_FOCUSED_GRAPH_NODES == 40
    assert data["truncated"] is True
    assert data["omitted_count"] > 0
    # Dense hub in Project B NEVER bypasses project scope!
    returned_paths = {n["path"] for n in data["nodes"]}
    assert "topics/proj-b" not in returned_paths
    assert not any(p.startswith("topics/proj-b/") for p in returned_paths)

    st, html = route(db, "/graph", {"project": ["proj-a"], "focus": ["topics/proj-a"], "depth": ["2"]})
    assert st == 200
    assert "Graph truncated at 40 nodes" in html
    graph_body = html.rsplit("</form>", 1)[1]
    assert "Proj B Dense Hub" not in graph_body
    assert "Proj B Secret" not in graph_body

    # Attempting to focus a page outside the selected project returns clean out-of-scope notice.
    st_oos, html_oos = route(db, "/graph", {"project": ["proj-a"], "focus": ["topics/proj-b"]})
    assert st_oos == 200
    assert "outside project" in html_oos
    assert "Proj B Secret" not in html_oos.rsplit("</form>", 1)[1]


def test_focused_graph_edge_dates_freshness_renderers_parity_and_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wikibricks import browse
    from wikibricks.projects import register_project
    from wikibricks.web_queries import focused_graph_data

    db = tmp_path / "dates_graph.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(
        store,
        project_key="proj-x",
        label="Project X",
        topic_path="topics/proj-x",
        workspace_root="/work/proj-x",
    )

    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="gx-1",
            user_id="dev",
            workspace="/work/proj-x",
            started_at="2026-12-18T10:00:00+00:00",
            updated_at="2026-12-18T10:00:00+00:00",
            metadata={"title": "Cursor Native Session", "omnigent_harness": "cursor-native"},
            events=[SessionEvent("1", "user", "Check graph")],
        )
    )
    store.write_page(
        "topics/proj-x",
        "Center Decision",
        {"summary": "Main center node", "body": "Center body"},
        source_ids=["session:gx-1"],
    )
    store.write_page("topics/proj-x/old-peer", "Old Peer", {"summary": "Old", "body": "Old"})
    store.write_page("topics/proj-x/new-peer", "New Peer", {"summary": "New", "body": "New"})
    store.write_page("topics/proj-x/stale-peer", "Stale Peer", {"summary": "Stale", "body": "Stale"})
    store.write_page("topics/proj-x/conflict-peer", "Conflict Peer", {"summary": "Conflict", "body": "Conflict"})

    raw_edges = [
        ("topics/proj-x", "topics/proj-x/old-peer", "extends", "manual"),
        ("topics/proj-x", "topics/proj-x/new-peer", "cites", "manual"),
        ("topics/proj-x", "topics/proj-x/stale-peer", "related", "local-curator"),
        ("topics/proj-x", "topics/proj-x/conflict-peer", "contradicts", "local-curator"),
        # Add a cycle: old-peer -> new-peer -> topics/proj-x
        ("topics/proj-x/old-peer", "topics/proj-x/new-peer", "related", "manual"),
        ("topics/proj-x/new-peer", "topics/proj-x", "related", "manual"),
    ]
    store.commit_edges(
        [
            {"source_path": src, "target_path": tgt, "link_type": lt, "origin": orig}
            for src, tgt, lt, orig in raw_edges
        ]
    )

    # Set deterministic timestamps:
    # - old-peer edge is OLD (2026-01-10), then old-peer page is EDITED recently (2026-12-20)!
    # - new-peer edge is genuinely NEW (2026-12-19).
    # - stale-peer page is >90 days old (2025-01-01) and its edge date is absent (empty -> unknown).
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE links SET created_at = '2026-01-10T00:00:00+00:00' "
            "WHERE target_page_id = (SELECT page_id FROM pages WHERE path = 'topics/proj-x/old-peer')"
        )
        conn.execute(
            "UPDATE links SET created_at = '2026-12-19T10:00:00+00:00' "
            "WHERE source_page_id = (SELECT page_id FROM pages WHERE path = 'topics/proj-x') "
            "AND target_page_id = (SELECT page_id FROM pages WHERE path = 'topics/proj-x/new-peer')"
        )
        conn.execute(
            "UPDATE links SET created_at = '' "
            "WHERE target_page_id = (SELECT page_id FROM pages WHERE path = 'topics/proj-x/stale-peer')"
        )
        conn.execute(
            "UPDATE pages SET updated_at = '2025-01-01T00:00:00+00:00' "
            "WHERE path = 'topics/proj-x/stale-peer'"
        )
        conn.execute(
            "UPDATE page_versions SET created_at = '2025-01-01T00:00:00+00:00' "
            "WHERE page_id = (SELECT page_id FROM pages WHERE path = 'topics/proj-x/stale-peer')"
        )
    # Edit old-peer AFTER changed_since: must NOT turn its old edge into [NEW]!
    store.write_page("topics/proj-x/old-peer", "Old Peer", {"summary": "Edited recently", "body": "Edited"})

    with store.connection() as conn:
        data = focused_graph_data(
            conn,
            project="proj-x",
            focus="topics/proj-x",
            depth=2,
            changed_since="2026-12-15",
        )

    edge_map = {(e["source_path"], e["target_path"], e["link_type"]): e for e in data["edges"]}
    old_edge = edge_map[("topics/proj-x", "topics/proj-x/old-peer", "extends")]
    new_edge = edge_map[("topics/proj-x", "topics/proj-x/new-peer", "cites")]
    unk_edge = edge_map[("topics/proj-x", "topics/proj-x/stale-peer", "related")]
    conf_edge = edge_map[("topics/proj-x", "topics/proj-x/conflict-peer", "contradicts")]

    assert old_edge["is_new"] is False and old_edge["date_known"] is True
    assert new_edge["is_new"] is True and new_edge["date_known"] is True
    assert unk_edge["is_new"] is False and unk_edge["date_known"] is False
    assert conf_edge["confidence_tier"] == "CONTRADICTS"

    node_map = {n["path"]: n for n in data["nodes"]}
    assert node_map["topics/proj-x/stale-peer"]["freshness"] == "stale"
    assert node_map["topics/proj-x/old-peer"]["freshness"] == "updated"

    # Verify BOTH Graphviz (if installed) and fallback SVG renderers expose the exact same scoped recentering links!
    query_params = {
        "project": ["proj-x"],
        "focus": ["topics/proj-x"],
        "depth": ["2"],
        "changed_since": ["2026-12-15"],
    }
    st_default, html_default = browse.route(db, "/graph", query_params)
    monkeypatch.setattr(browse, "_find_dot", lambda: None)
    st_fallback, html_fallback = browse.route(db, "/graph", query_params)

    for st_val, html_val in ((st_default, html_default), (st_fallback, html_fallback)):
        assert st_val == 200
        assert "<svg" in html_val and "</svg>" in html_val
        assert "[EXPLICIT]" in html_val
        assert "[INFERRED]" in html_val
        assert "[CONTRADICTS]" in html_val
        assert "[NEW]" in html_val
        assert "edge date unknown" in html_val
        assert "[STALE" in html_val
        # Recentering links preserve filters for Back/Forward navigation
        assert "project=proj-x" in html_val
        assert "depth=2" in html_val
        assert "changed_since=2026-12-15" in html_val
        assert "focus=topics%2Fproj-x%2Fold-peer" in html_val
        # Selected-node evidence panel and accessible list present
        assert "How did we learn this?" in html_val
        assert "Accessible graph list" in html_val
        assert "Cursor Native Session" in html_val

    # Harness filter narrows to cursor-native evidence
    st_h, html_h = browse.route(db, "/graph", {"project": ["proj-x"], "harness": ["cursor-native"]})
    assert st_h == 200
    assert "Cursor Native Session" in html_h


def _traced_sql(monkeypatch) -> list[str]:
    import sqlite3

    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    return statements


def _has_integrity_sql(statements: list[str]) -> bool:
    return any("quick_check" in s.lower() or "integrity_check" in s.lower() for s in statements)


def test_today_and_health_skip_integrity_check_unless_requested(tmp_path: Path, monkeypatch):
    from wikibricks.browse import route

    db = tmp_path / "fast.db"
    SQLiteStore(db).migrate()
    monkeypatch.setenv("HOME", str(tmp_path))

    statements = _traced_sql(monkeypatch)
    status, today_html = route(db, "/", {})
    assert status == 200
    assert not _has_integrity_sql(statements)

    status, health_html = route(db, "/health", {})
    assert status == 200
    assert not _has_integrity_sql(statements)
    assert "not checked" in health_html.lower()
    assert 'href="/health?integrity=1"' in health_html
    assert "<script" not in health_html.lower()

    status, checked_html = route(db, "/health", {"integrity": ["1"]})
    assert status == 200
    assert _has_integrity_sql(statements)
    assert "not checked" not in checked_html.lower()
    assert 'href="/health?integrity=1"' not in checked_html


def test_today_builds_project_catalog_once(tmp_path: Path, monkeypatch):
    from wikibricks import projects as projects_module
    from wikibricks.browse import route

    db = tmp_path / "catalog.db"
    SQLiteStore(db).migrate()
    monkeypatch.setenv("HOME", str(tmp_path))

    calls: list[int] = []
    real_build = projects_module._build_catalog

    def counting_build(*args, **kwargs):
        calls.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(projects_module, "_build_catalog", counting_build)
    status, _html = route(db, "/", {})
    assert status == 200
    assert len(calls) == 1
