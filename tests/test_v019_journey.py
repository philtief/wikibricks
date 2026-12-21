"""Synthetic end-to-end acceptance journey for WikiBricks v0.19.0 (R01-R09)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from wikibricks import continuation, mcp_server
from wikibricks.browse import route
from wikibricks.capture import capture_local_tick
from wikibricks.cli import main as cli_main
from wikibricks.config import load_config
from wikibricks.curation import (
    ReviewPreviewError,
    build_manifest,
    create_patch,
    get_or_create_replica_id,
    preview_group,
    review_group,
    store_manifest,
)
from wikibricks.doctor import build_doctor_report
from wikibricks.omnigent_install import install_integrations
from wikibricks.projects import register_project
from wikibricks.storage.sqlite_store import SQLiteStore


def _create_synthetic_omnigent_db(path: Path) -> str:
    """Create a synthetic Omnigent chat.db matching the real local schema."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE conversations (id BLOB, created_at INT, updated_at INT, "
            "title TEXT, archived INT, agent_id BLOB, workspace_id INT)"
        )
        conn.execute("CREATE TABLE agents (id BLOB, name TEXT, workspace_id INT)")
        conn.execute(
            "CREATE TABLE conversation_items (conversation_id BLOB, workspace_id INT, "
            "position INT, type INT, data TEXT)"
        )
        conv_id = bytes.fromhex("11" * 16)
        agent_id = bytes.fromhex("22" * 16)
        conn.execute("INSERT INTO agents VALUES (?, ?, ?)", (agent_id, "claude-native", 0))
        conn.execute(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?)",
            (conv_id, 1797667200, 1797669000, "Plan backward-compatible upgrade", 0, agent_id, 0),
        )
        items = [
            (1, {"role": "user", "content": [{"text": "Keep API schema backward-compatible."}]}),
            (
                1,
                {
                    "role": "assistant",
                    "content": "Agreed. We will add a compatibility guard and test backup restore.",
                },
            ),
        ]
        for pos, (itype, data) in enumerate(items):
            conn.execute(
                "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?)",
                (conv_id, 0, pos, itype, json.dumps(data)),
            )
        conn.commit()
        return "11" * 16
    finally:
        conn.close()


def test_v019_end_to_end_synthetic_journey(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    db_path = tmp_path / "wikibricks.db"
    og_db = tmp_path / "synthetic-omnigent.db"
    conv_ext_id = _create_synthetic_omnigent_db(og_db)

    store = SQLiteStore(db_path)
    store.migrate()

    # R01: Register two isolated projects so cross-project boundaries are verified throughout.
    register_project(
        store,
        project_key="example-api",
        label="Example API",
        topic_path="topics/example-api",
        omnigent_server="local://omnigent",
        omnigent_project_id="og-proj-42",
        workspace_root="/work/example-api",
    )
    register_project(
        store,
        project_key="other-service",
        label="Other Service",
        topic_path="topics/other-service",
        workspace_root="/work/other-service",
    )

    # R04: Opt-in local incremental capture from synthetic Omnigent SQLite DB.
    cfg = replace(
        load_config(home=fake_home),
        database_path=db_path,
        capture_local_enabled=True,
        capture_local_db_path=og_db,
        capture_local_user_id="dev-user",
    )
    cap_res = capture_local_tick(store, cfg)
    assert cap_res["status"] == "ok"
    assert cap_res["imported"] == 1

    # Associate the captured session explicitly with example-api (preserving immutable session events).
    from wikibricks.projects import move_session_project

    with store.connection() as conn:
        captured_sid = conn.execute(
            "SELECT session_id FROM sessions WHERE external_id = ?", (conv_ext_id,)
        ).fetchone()[0]
    move_session_project(store, str(captured_sid), "example-api")

    # Seed project decision page (explicit citation + pruned source + inferred peer) and unrelated project page.
    store.write_page(
        "topics/example-api/runbook",
        "Example API Runbook",
        {"summary": "Upgrade runbook v1.", "body": "Step 1: backup. Step 2: migrate."},
    )
    store.write_page(
        "topics/example-api",
        "Example API Architecture",
        {"summary": "Keep schema backward-compatible.", "body": "Guard migrations and rehearse restore."},
        source_ids=[f"session:{conv_ext_id}", "session:pruned-source-404"],
    )
    store.write_page(
        "topics/other-service",
        "Other Service Secret",
        {"summary": "Unrelated project note.", "body": "Must not leak into example-api."},
    )
    store.commit_edges(
        [
            {
                "source_path": "topics/example-api",
                "target_path": "topics/example-api/runbook",
                "link_type": "extends",
                "origin": "manual",
            },
            {
                "source_path": "topics/example-api",
                "target_path": "topics/other-service",
                "link_type": "related",
                "origin": "local-curator",
            },
        ]
    )

    # R02: Save a guarded handoff checkpoint via CLI stdin and reject a stale expected_version.
    handoff_payload = json.dumps(
        {
            "expected_version": 0,
            "summary": "Compatibility guard drafted in Claude Code.",
            "decisions": ["Keep schema backward-compatible"],
            "completed": ["Captured Omnigent session"],
            "open": ["Run backup restore rehearsal"],
            "next_action": "Verify upgrade in Cursor",
            "harness": "claude-native",
        }
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(handoff_payload))
    assert cli_main(["--database-path", str(db_path), "handoff", "--project", "example-api", "--stdin", "--json"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["version"] == 1

    # Replaying the exact same payload is idempotent (unchanged, exit 0).
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(handoff_payload))
    assert cli_main(["--database-path", str(db_path), "handoff", "--project", "example-api", "--stdin", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"

    # A conflicting write with stale expected_version=0 must be rejected (exit 1).
    conflicting_handoff = json.dumps(
        {
            "expected_version": 0,
            "summary": "Conflicting stale handoff.",
            "next_action": "Should fail",
            "harness": "cursor",
        }
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(conflicting_handoff))
    assert cli_main(["--database-path", str(db_path), "handoff", "--project", "example-api", "--stdin", "--json"]) == 1
    capsys.readouterr()

    # R03: Switch client -> install standalone Cursor integration cleanly into fake HOME & verify 5 MCP tools.
    install_res = install_integrations(
        home=fake_home,
        which=lambda name: {
            "cursor": "/usr/local/bin/cursor",
            "wikibricks-mcp": "/usr/local/bin/wikibricks-mcp",
        }.get(name),
        run=lambda *_a, **_k: None,
    )
    assert install_res["harnesses"]["cursor"] == "configured"
    assert (fake_home / ".cursor" / "mcp.json").is_file()
    assert (fake_home / ".cursor" / "skills" / "wikibricks-memory" / "SKILL.md").is_file()

    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(db_path))
    tools = mcp_server._build_tools()
    assert sorted(tools.keys()) == [
        "wiki_index",
        "wiki_promote_answer",
        "wiki_read_full",
        "wiki_search",
        "wiki_write_page",
    ]
    mcp_resume = mcp_server.dispatch_tool(
        "wiki_search",
        {"query": "upgrade", "project": "example-api", "mode": "resume"},
        tools=tools,
    )
    assert mcp_resume["status"] == "ok"
    assert mcp_resume["project"]["project_key"] == "example-api"
    assert "Verify upgrade in Cursor" in mcp_resume["briefing"]
    assert "Other Service Secret" not in mcp_resume["briefing"]

    # R02 + R03: Resume offline via CLI (including --continue-with preview without launching anything).
    assert cli_main(["--database-path", str(db_path), "resume", "--project", "example-api", "--offline", "--json"]) == 0
    cli_resume = json.loads(capsys.readouterr().out)
    assert cli_resume["project"]["project_key"] == "example-api"
    assert cli_resume["next_action"] == "Verify upgrade in Cursor"

    assert (
        cli_main(
            [
                "--database-path",
                str(db_path),
                "resume",
                "--project",
                "example-api",
                "--continue-with",
                "codex-native",
                "--offline",
                "--json",
            ]
        )
        == 0
    )
    cont_preview = json.loads(capsys.readouterr().out)
    assert cont_preview["can_launch"] is False
    assert "Verify upgrade in Cursor" in cont_preview["briefing"]["briefing"]

    # R06 + R07: Open Today, project detail, timeline, and page evidence attribution.
    st_today, html_today = route(db_path, "/", {})
    assert st_today == 200
    assert html_today.index("Continue working") < html_today.index("Totals:")
    assert "Verify upgrade in Cursor" in html_today
    assert "claude-native" in html_today

    st_proj, html_proj = route(db_path, "/project/example-api", {})
    assert st_proj == 200
    assert "Example API Architecture" in html_proj
    assert "Other Service Secret" not in html_proj

    st_page, html_page = route(db_path, "/page/topics/example-api", {})
    assert st_page == 200
    assert "How did we learn this?" in html_page
    assert "[EXPLICIT CITATION]" in html_page
    assert "Plan backward-compatible upgrade" in html_page
    assert "session:pruned-source-404" in html_page
    assert "[UNAVAILABLE: source pruned or absent]" in html_page
    assert "Agreed. We will add a compatibility guard" not in html_page  # Raw transcript hidden by default

    st_tl, html_tl = route(db_path, "/timeline", {"project": ["example-api"]})
    assert st_tl == 200
    assert "Plan backward-compatible upgrade" in html_tl

    # R08: Filter focused project graph (scoped, zero cross-project bleed).
    st_g, html_g = route(
        db_path,
        "/graph",
        {
            "project": ["example-api"],
            "focus": ["topics/example-api"],
            "depth": ["2"],
            "changed_since": ["2026-12-15"],
        },
    )
    assert st_g == 200
    assert "<svg" in html_g and "</svg>" in html_g
    graph_body = html_g.rsplit("</form>", 1)[1]
    assert "Example API Runbook" in graph_body
    assert "Other Service Secret" not in graph_body

    # R09: Store 2-group curation run -> preview g1 -> intervening edit blocks g1 -> safely approve sibling g2!
    s_arch = store.current_page_state("topics/example-api")
    s_runbook = store.current_page_state("topics/example-api/runbook")
    assert s_arch and s_runbook
    g1, g2 = uuid4(), uuid4()
    manifest = build_manifest(
        replica_id=get_or_create_replica_id(store),
        input_watermark=1,
        patches=[
            create_patch(
                operation="update_page",
                path="topics/example-api",
                proposal={
                    "title": "Example API Architecture",
                    "page_type": "concept",
                    "content": {"summary": "Proposed arch update.", "body": "Proposed arch body."},
                    "content_text": "Proposed arch update. Proposed arch body.",
                    "tags": [],
                    "source_ids": ["session:og-sess-100"],
                    "parent_id": None,
                    "chunk_index": None,
                },
                base_version_id=s_arch["version_id"],
                base_content_hash=s_arch["content_hash"],
                group_id=g1,
                position=0,
                evidence_ids=["session:og-sess-100"],
                reason="Update architecture note",
                risk_class="medium",
            ),
            create_patch(
                operation="update_page",
                path="topics/example-api/runbook",
                proposal={
                    "title": "Example API Runbook",
                    "page_type": "guide",
                    "content": {"summary": "Upgrade runbook v2.", "body": "Step 1: backup. Step 2: verify."},
                    "content_text": "Upgrade runbook v2. Step 1: backup. Step 2: verify.",
                    "tags": [],
                    "source_ids": ["session:og-sess-100"],
                    "parent_id": None,
                    "chunk_index": None,
                },
                base_version_id=s_runbook["version_id"],
                base_content_hash=s_runbook["content_hash"],
                group_id=g2,
                position=0,
                evidence_ids=["session:og-sess-100"],
                reason="Update runbook",
                risk_class="medium",
            ),
        ],
    )
    store_manifest(store, manifest)
    run_id = UUID(manifest["run_id"])

    p_g1 = preview_group(store, run_id, g1)
    p_g2 = preview_group(store, run_id, g2)
    st_rev, html_rev = route(db_path, "/review", {})
    assert st_rev == 200
    assert p_g1["preview_id"] in html_rev and p_g2["preview_id"] in html_rev

    # Intervening local edit on topics/example-api blocks stale approval of g1!
    store.write_page(
        "topics/example-api",
        "Example API Architecture",
        {"summary": "Manual local edit.", "body": "Local human decision wins."},
    )
    with pytest.raises(ReviewPreviewError) as exc_info:
        review_group(store, run_id, g1, action="approve", preview_id=p_g1["preview_id"])
    assert exc_info.value.code == "preview_changed"

    # Safely review sibling group g2 via CLI with interactive confirmation.
    monkeypatch.setattr(continuation, "interactive_confirm", lambda _p="": True)
    assert (
        cli_main(
            [
                "--database-path",
                str(db_path),
                "sync",
                "review",
                str(run_id),
                str(g2),
                "--action",
                "approve",
                "--preview-id",
                p_g2["preview_id"],
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "applied"
    assert store.read_page("topics/example-api/runbook")["version"] == 2

    # g1 is still pending and now classified stale; keep-local closes the run cleanly.
    p_g1_stale = preview_group(store, run_id, g1)
    assert p_g1_stale["state"] == "stale"
    review_group(store, run_id, g1, action="keep-local", preview_id=p_g1_stale["preview_id"])

    # R05: CLI doctor and browser /health agree on counts & statuses, offline, read-only.
    assert cli_main(["--database-path", str(db_path), "doctor", "--json"]) == 0
    cli_doc = json.loads(capsys.readouterr().out)
    direct_doc = build_doctor_report(db_path, home=fake_home)
    assert cli_doc["review"]["pending_groups"] == 0
    assert cli_doc["overall_status"] == direct_doc["overall_status"]
    st_h, html_h = route(db_path, "/health", {})
    assert st_h == 200
    assert "Pending review groups: 0" in html_h
