from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from wikibricks.activity import monday
from wikibricks.map_data import detect_groups, map_data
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
        status, home = route(store.database_path, "/today", {})
        timeline = route(store.database_path, "/timeline", {})[1]
        search = route(store.database_path, "/search", {"q": ["Contoso"]})[1]
        with_sessions = route(store.database_path, "/search", {"q": ["Contoso"], "sessions": ["1"]})[1]
        page = route(store.database_path, "/page/topics/contoso", {})[1]
        session = route(store.database_path, f"/page/{session_path}", {})[1]
        missing = route(store.database_path, "/page/topics/none", {})[0]

    assert status == 200
    assert "Contoso chose Lakebase." in home and 'href="/page/topics/contoso"' in home
    assert "Contoso weekly sync" in timeline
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
            assert "unsafe" not in response.headers["Content-Security-Policy"]
            assert "img-src 'self'" in response.headers["Content-Security-Policy"]
            assert '<link rel="icon" href="/static/icon.svg" type="image/svg+xml">' in response.read().decode()
        for path, content_type in [
            ("/static/app.css", "text/css; charset=utf-8"),
            ("/static/map.js", "text/javascript; charset=utf-8"),
            ("/static/icon.svg", "image/svg+xml"),
            ("/static/fonts/source-sans-3-latin.woff2", "font/woff2"),
            ("/map.json", "application/json"),
        ]:
            with opener.open(f"{base}{path}") as response:
                assert response.headers["Content-Type"] == content_type and response.read()
        with pytest.raises(HTTPError) as outside:
            opener.open(f"{base}/static/../browse.py")
        assert outside.value.code == 404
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
    assert 'href="/?page=topics%2Falpha"' in alpha_html
    # Link type and confidence tier chips appear on outgoing and incoming links
    assert "extends" in alpha_html and "EXTRACTED" in alpha_html
    assert "cites" in alpha_html and "AMBIGUOUS" in alpha_html
    assert "INFERRED" in alpha_html
    # Contradiction callout appears on both sides of a contradicts edge
    assert "callout" in alpha_html and "contradicts" in alpha_html
    assert 'href="/page/topics/conflict"' in alpha_html
    assert "callout" in conflict_html and 'href="/page/topics/alpha"' in conflict_html


def test_today_dashboard_projects_health_and_empty_state(tmp_path: Path):
    from wikibricks.browse import make_server, route
    from wikibricks.client import WikiClient
    from wikibricks.continuity import save_handoff
    from wikibricks.doctor import build_doctor_report
    from wikibricks.projects import register_project

    # 1. Empty initialized DB renders usefully without Omnigent
    empty_db = tmp_path / "empty.db"
    SQLiteStore(empty_db).migrate()
    st_empty, html_empty = route(empty_db, "/today", {})
    assert st_empty == 200
    assert "No sessions recorded yet" in html_empty
    assert "Nothing recorded in these days" in route(empty_db, "/timeline", {})[1]
    assert "No project with more than one piece of work" in route(empty_db, "/projects", {})[1]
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

    st_today, today_html = route(db, "/today", {})
    assert st_today == 200
    # The last pieces of work, with the last question and the saved next step
    assert "Pick up where you left off" in today_html and "You last asked: Check schema" in today_html
    assert today_html.count("Next step: Verify upgrade path") == 1
    assert 'href="/project/example-api"' in today_html
    # XSS escaping on project label
    assert "&lt;unsafe&gt;" in today_html and "<unsafe>" not in today_html

    # Projects & unfiled discovery
    st_projs, projs_html = route(db, "/projects", {})
    assert st_projs == 200
    assert "Example API" in projs_html
    assert "Unfiled mystery session" in projs_html

    # Project detail matches CLI briefing and provides read-only selectable CLI commands
    st_detail, detail_html = route(db, "/project/example-api", {})
    assert st_detail == 200
    assert "Verify upgrade path" in detail_html
    assert "wikibricks resume --project example-api</pre>" in detail_html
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


def test_page_shows_the_evidence_behind_it(tmp_path: Path):
    from wikibricks.browse import route
    from wikibricks.client import WikiClient
    from wikibricks.projects import register_project

    db = tmp_path / "evidence.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(store, project_key="proj-e", label="Proj E", topic_path="topics/proj-e")
    store.ingest_session(
        SessionRecord(
            harness="codex",
            external_id="eq-00",
            user_id="dev",
            started_at="2026-12-19T12:00:00+00:00",
            metadata={"title": "Equal Session 00"},
            events=[SessionEvent("1", "user", "Work item 00")],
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
    status, today_html = route(db, "/today", {})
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
    status, _html = route(db, "/today", {})
    assert status == 200
    assert len(calls) == 1


def test_groups_follow_the_links_and_ignore_the_order_of_pages():
    left, right = ["a", "b", "c", "d"], ["w", "x", "y", "z"]
    links = [(p, q) for side in (left, right) for i, p in enumerate(side) for q in side[i + 1 :]] + [("d", "w")]

    groups = detect_groups([*left, *right, "alone"], links)

    assert {groups[n] for n in left} == {groups["a"]}
    assert {groups[n] for n in right} == {groups["w"]} != {groups["a"]}
    assert groups["alone"] not in (groups["a"], groups["w"])


def test_map_holds_pages_links_groups_and_the_sessions_behind_a_topic(tmp_path: Path):
    from wikibricks.browse import route

    store = _graph_store(tmp_path)
    store.write_page("_meta/index", "Index", {"summary": "s", "body": "b"}, page_type="synthesis")
    for part in ("plan", "review"):
        store.write_page(f"topics/twin-{part}", f"Twin: {part}", {"summary": "s", "body": "b"}, page_type="concept")
    store.ingest_session(
        SessionRecord(
            harness="codex",
            external_id="s2",
            user_id="u",
            started_at="2026-11-01T10:00:00+00:00",
            metadata={"title": "Filed nowhere"},
            events=[SessionEvent("e1", "user", "Hello")],
        )
    )
    session = store.ingest_session(
        SessionRecord(
            harness="codex",
            external_id="s1",
            user_id="u",
            started_at="2026-12-01T10:00:00+00:00",
            metadata={"title": "Alpha question"},
            events=[SessionEvent("e1", "user", "What about alpha?")],
        )
    )
    with store.connection() as conn, conn:
        session_id, session_path = conn.execute(
            "SELECT session_id, page_path FROM sessions WHERE title = 'Alpha question'"
        ).fetchone()
        conn.execute(
            "INSERT INTO session_topics (session_id, page_path, origin, created_at) VALUES (?, ?, 'test', ?)",
            (session_id, "topics/alpha", "2026-12-01T10:00:00+00:00"),
        )
        data = map_data(conn)

    assert session
    index = {page["path"]: i for i, page in enumerate(data["pages"])}
    assert "_meta/index" not in index and session_path not in index
    alpha = data["pages"][index["topics/alpha"]]
    assert (alpha["title"], alpha["summary"]) == ("Alpha Hub", "Main alpha hub.")
    assert alpha["group"] == data["pages"][index["topics/alpha-one"]]["group"]
    assert data["pages"][index["topics/lakebase-sync"]]["group"] is None  # no links yet
    assert "Alpha Hub" in [group["name"] for group in data["groups"]]
    assert [index["topics/conflict"], index["topics/alpha"], "contradicts"] in data["links"]
    labels = [page["label"] for page in data["pages"]]
    assert {"Twin: plan", "Twin: review"} <= set(labels) and len(set(labels)) == len(labels)
    assert [(s["title"], s["page"]) for s in data["sessions"][1:]] == [("Filed nowhere", None)]  # search still finds it
    assert "1 of 2 sessions" in route(store.database_path, "/", {})[1]
    assert data["sessions"][:1] == [
        {
            "page": index["topics/alpha"],
            "path": session_path,
            "title": "Alpha question",
            "harness": "codex",
            "date": "2026-12-01",
        }
    ]


def test_map_of_an_empty_store_is_empty(tmp_path: Path):
    store = SQLiteStore(tmp_path / "empty.db")
    store.migrate()
    with store.connection() as conn:
        data = map_data(conn)
    assert (data["pages"], data["links"], data["groups"], data["sessions"]) == ([], [], [], [])


def test_map_page_lists_every_page_as_text_and_keeps_the_old_address(tmp_path: Path):
    from wikibricks.browse import route

    store = _graph_store(tmp_path)
    empty = SQLiteStore(tmp_path / "empty.db")
    empty.migrate()
    status, html = route(store.database_path, "/", {})

    assert status == 200
    assert html.count("<details ") == html.count("</details>") > 1
    for page in store.list_pages("topics/"):
        assert f'href="/page/{page["path"]}" data-page="{page["path"]}"' in html
    assert "style=" not in html and "<style" not in html  # the policy would block it
    assert route(store.database_path, "/graph", {"focus": ["topics/alpha"]}) == (200, html)
    assert "Nothing on the map yet" in route(empty.database_path, "/", {})[1]
    assert "Try fewer words" in route(empty.database_path, "/search", {"q": ["nowhere"], "sessions": ["1"]})[1]


def _work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SQLiteStore:
    monkeypatch.setenv("HOME", str(tmp_path))
    store = SQLiteStore(tmp_path / "work.db")
    store.migrate()
    noon = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    seeds = [
        *[(f"triage ({at:%Y-%m-%d %H:%M})", at, "/w/ops") for at in (noon - timedelta(hours=h) for h in range(5))],
        ("Fix the importer", noon, "/w/shop"),
        ("Plan <b>launch</b>", noon - timedelta(days=1), "/w/shop"),
        ("Old plan", noon - timedelta(days=400), "/w/shop"),
        ("First draft", noon - timedelta(days=60), "/w/paused"),
        ("Second draft", noon - timedelta(days=61), "/w/paused"),
        ("\x7f\x7f\x7f", noon - timedelta(days=400), "/w/keys"),
    ]
    for number, (title, at, workspace) in enumerate(seeds):
        store.ingest_session(
            SessionRecord(
                harness="codex",
                external_id=f"s{number}",
                user_id="u",
                workspace=workspace,
                started_at=at.isoformat(),
                updated_at=at.isoformat(),
                metadata={"title": title},
                events=[
                    SessionEvent("1", "user", f"question {number}"),
                    SessionEvent("2", "user", "<task-notification>done</task-notification>"),
                ],
            )
        )
    return store


def test_repeated_runs_of_a_job_count_as_one_piece_of_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from wikibricks.activity import count_by, distinct, last_question, sessions_as_work

    store = _work(tmp_path, monkeypatch)
    with store.connection() as conn:
        sessions = sessions_as_work(conn)
        importer = next(work for work in sessions if work.title == "Fix the importer")
        assert last_question(conn, importer.session_id) == "question 5"  # what the harness added is skipped

    triage = [work for work in distinct(sessions) if work.title == "triage"]
    assert [(work.runs, work.scheduled) for work in triage] == [(5, True)]
    assert count_by(sessions, lambda day: day)[date.today()] == 2
    assert any(work.title.startswith("Untitled session") for work in sessions)  # its title has no visible character


def test_today_projects_and_timeline_show_work_by_what_and_when(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from wikibricks.browse import route

    db = _work(tmp_path, monkeypatch).database_path
    today, yesterday = date.today(), date.today() - timedelta(days=1)
    today_html = route(db, "/today", {})[1]
    assert "Fix the importer" in today_html and "triage" not in today_html  # nobody has to pick up a scheduled run

    projects_html = route(db, "/projects", {})[1]
    assert f"since={monday(today)}&amp;until={monday(today) + timedelta(days=6)}" in projects_html
    active, quiet = projects_html.split("<summary>1 quiet project</summary>")  # folded away
    assert "Fix the importer" in active and "First draft" not in active and "First draft" in quiet

    week = route(db, "/timeline", {})[1]
    assert week.count(">triage</a>") == 1 and "5 sessions" in week
    assert "Plan &lt;b&gt;launch&lt;/b&gt;" in week and "Old plan" not in week
    day = route(db, "/timeline", {"since": [str(yesterday)], "until": [str(yesterday)]})[1]
    assert "launch" in day and "Fix the importer" not in day
    for bad in ({"since": ["x"]}, {"until": ["2026-99-99"]}, {"since": [str(today)], "until": [str(yesterday)]}):
        assert route(db, "/timeline", bad)[0] == 200
