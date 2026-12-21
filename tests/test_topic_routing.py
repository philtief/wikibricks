from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from wikibricks.config import load_config
from wikibricks.curation.backlog import (
    curation_backlog,
    load_curation_backlog,
    session_targets,
    unrouted_sessions,
)
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks_curator.curator import run_curator
from wikibricks_curator.evidence import build_request
from wikibricks_curator.router import route_sessions

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
HOME = Path("/Users/u")


def _timestamp(offset_hours: int) -> str:
    return (NOW - timedelta(hours=offset_hours)).isoformat()


def _store(tmp_path: Path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "wikibricks.db")
    store.migrate()
    return store


def _ingest(
    store: SQLiteStore,
    external_id: str,
    workspace: str,
    updated_at: str = _timestamp(1),
) -> str:
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id=external_id,
            user_id="user",
            workspace=workspace,
            updated_at=updated_at,
            events=[SessionEvent("0", "user", f"{external_id} content")],
        )
    )
    with store.connection(write=True) as conn:
        return conn.execute(
            "SELECT session_id FROM sessions "
            "WHERE harness = 'test-harness' AND external_id = ?",
            (external_id,),
        ).fetchone()[0]


def test_session_targets_route_by_rows_and_pages(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page(
        "topics/agent-atlas",
        "Agent Atlas (agent-compliance-cockpit)",
        {"summary": "atlas", "body": "page"},
    )
    routed = _ingest(store, "routed", "/Users/u/work/covered")
    routed_none = _ingest(store, "routed-none", "/Users/u/work/covered")
    generic = _ingest(store, "generic", str(HOME / "code"))
    home = _ingest(store, "home", str(HOME))
    covered = _ingest(store, "covered", str(HOME / "agent-compliance-cockpit"))
    uncovered = _ingest(store, "uncovered", str(HOME / "uncovered-project"))

    with store.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, ?, 'manual', ?)",
            [
                (routed, "topics/agent-atlas", _timestamp(2)),
                (routed_none, None, _timestamp(2)),
            ],
        )
        targets = session_targets(conn, home=HOME)

    assert targets[routed] == "topics/agent-atlas"
    assert targets[routed_none] is None
    assert targets[generic] is None
    assert targets[home] is None
    assert targets[covered] == "topics/agent-atlas"
    assert targets[uncovered] == "topics/uncovered-project"


def test_session_targets_honours_a_generic_override(tmp_path: Path):
    store = _store(tmp_path)
    overridden = _ingest(store, "overridden", str(HOME / "custom"))
    project = _ingest(store, "project", str(HOME / "custom" / "project"))

    with store.connection(write=True) as conn:
        targets = session_targets(conn, generic=("custom",), home=HOME)

    assert targets[overridden] is None
    assert targets[project] == "topics/project"


def test_generated_id_folders_are_container_folders(tmp_path: Path):
    store = _store(tmp_path)
    hex_run = _ingest(store, "hex-run", str(HOME / "inbox-agent-runs" / "1a1314bdd0a00072"))
    uuid_run = _ingest(store, "uuid-run", str(HOME / "runs" / "465e2232-4ab5-5e2c-b1da-18d7e164e40c"))
    project = _ingest(store, "project", str(HOME / "code" / "cafe-dashboard"))

    with store.connection(write=True) as conn:
        targets = session_targets(conn, generic=(), home=HOME)

    assert targets[hex_run] is None
    assert targets[uuid_run] is None
    assert targets[project] == "topics/cafe-dashboard"


def test_unrouted_sessions_returns_only_recent_container_folder_sessions(tmp_path: Path):
    store = _store(tmp_path)
    generic = _ingest(store, "generic", str(HOME / "code"), _timestamp(1))
    home = _ingest(store, "home", str(HOME), _timestamp(2))
    old = _ingest(store, "old", str(HOME / "code"), _timestamp(10))
    routed = _ingest(store, "routed", str(HOME / "code"), _timestamp(3))
    project = _ingest(store, "project", str(HOME / "project"), _timestamp(1))
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, 'topics/agent-atlas', 'manual', ?)",
            (routed, _timestamp(4)),
        )

    with store.connection() as conn:
        result = unrouted_sessions(conn, since=_timestamp(5), home=HOME)

    assert set(result) == {generic, home}
    assert old not in result
    assert routed not in result
    assert project not in result


def test_curation_backlog_groups_by_routed_pages(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page(
        "topics/agent-atlas",
        "Agent Atlas (agent-compliance-cockpit)",
        {"summary": "atlas", "body": "page"},
    )
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE pages SET updated_at = ? WHERE path = 'topics/agent-atlas'",
            (_timestamp(3),),
        )
    project_one = _ingest(store, "one", str(HOME / "agent-compliance-cockpit"))
    project_two = _ingest(store, "two", str(HOME / "agent-compliance-cockpit"))
    routed = _ingest(store, "routed", str(HOME / "code"))
    unrouted = _ingest(store, "unrouted", str(HOME / "code"))
    routed_none = _ingest(store, "none", str(HOME / "agent-compliance-cockpit"))
    with store.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, ?, 'manual', ?)",
            [
                (routed, "topics/agent-atlas", _timestamp(2)),
                (routed_none, None, _timestamp(2)),
            ],
        )
        targets = session_targets(conn, home=HOME)

    sessions = [
        (project_one, str(HOME / "agent-compliance-cockpit"), _timestamp(1)),
        (project_two, str(HOME / "agent-compliance-cockpit"), _timestamp(1)),
        (routed, str(HOME / "code"), _timestamp(1)),
        (unrouted, str(HOME / "code"), _timestamp(1)),
        (routed_none, str(HOME / "agent-compliance-cockpit"), _timestamp(1)),
    ]
    pages = [
        (
            "topics/agent-atlas",
            "Agent Atlas (agent-compliance-cockpit)",
            _timestamp(3),
        )
    ]
    result = curation_backlog(sessions, pages, now=NOW, targets=targets)

    assert targets[unrouted] is None
    assert len(result) == 1
    item = result[0]
    assert item["project"] == "agent-atlas"
    assert item["living_page"] == "topics/agent-atlas"
    assert item["workspaces"] == [
        str(HOME / "agent-compliance-cockpit"),
        str(HOME / "code"),
    ]
    assert item["workspace"] == str(HOME / "agent-compliance-cockpit")
    assert item["new_sessions"] == 3
    assert item["pages"] == ["topics/agent-atlas"]


def test_build_request_selects_routed_sessions(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/agent-atlas", "Agent Atlas", {"summary": "a", "body": "b"})
    routed = _ingest(store, "routed", str(HOME / "code"))
    unrouted = _ingest(store, "unrouted", str(HOME / "code"))
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, 'topics/agent-atlas', 'manual', ?)",
            (routed, _timestamp(2)),
        )
    item = {
        "project": "agent-atlas",
        "living_page": "topics/agent-atlas",
        "new_sessions": 1,
        "last_session_at": _timestamp(1),
        "pages": ["topics/agent-atlas"],
        "last_page_update": None,
    }

    with store.connection(write=True) as conn:
        result = build_request(conn, item, related=0)

    texts = [entry["text"] for entry in result["request"]["evidence"]]
    assert texts == ["routed content"]
    assert result["request"]["living_page"] == "topics/agent-atlas"
    with store.connection() as conn:
        assert session_targets(conn, home=HOME)[unrouted] is None


def test_config_defaults_environment_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    defaults = load_config(home=tmp_path / "home", environ={})
    assert defaults.curation_generic_workspaces == (
        "code",
        "emails",
        "work",
        "projects",
        "repos",
        "src",
        "documents",
        "desktop",
        "downloads",
        "tmp",
    )

    monkeypatch.setenv("WIKIBRICKS_CURATION_GENERIC_WORKSPACES", "code, Custom Workspace")
    overridden = load_config(home=tmp_path / "home")
    assert overridden.curation_generic_workspaces == ("code", "Custom Workspace")

    with pytest.raises(ValueError, match="WIKIBRICKS_CURATION_GENERIC_WORKSPACES"):
        load_config(
            home=tmp_path / "home",
            environ={"WIKIBRICKS_CURATION_GENERIC_WORKSPACES": "code,"},
        )


def test_migrations_apply_and_delete_session_topics_with_sessions(tmp_path: Path):
    store = _store(tmp_path)
    session_id = _ingest(store, "routed", str(HOME / "code"))
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, 'topics/agent-atlas', 'manual', ?)",
            (session_id, _timestamp(2)),
        )
        count = conn.execute("SELECT count(*) FROM session_topics").fetchone()[0]
    store.migrate()
    with store.connection(write=True) as conn:
        conn.execute("DROP TABLE session_topics")
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = '0004_session_topics.sql'"
        )
    store.migrate()
    with store.connection() as conn:
        assert count == 1
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        remaining = conn.execute("SELECT count(*) FROM session_topics").fetchone()[0]

    assert remaining == 0


def _topic_routes(store: SQLiteStore, external_ids: tuple[str, ...]) -> list[str]:
    return [_ingest(store, external_id, str(HOME / "code")) for external_id in external_ids]


def test_route_sessions_writes_model_routes_and_builds_backlog(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page(
        "topics/agent-atlas",
        "Agent Atlas",
        {"summary": "Atlas summary", "body": "Atlas body"},
    )
    store.write_page("projects/unity", "Unity", {"summary": "Unity", "body": "project"})
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE pages SET updated_at = ? WHERE path = 'topics/agent-atlas'",
            (_timestamp(4),),
        )
    atlas, unity, quick = _topic_routes(store, ("atlas", "unity", "quick"))
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def chat(prompt: str, request: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
        calls.append((prompt, request, schema))
        return {
            "routes": [
                {"session_id": atlas, "page_path": "topics/agent-atlas", "reason": "atlas"},
                {"session_id": unity, "page_path": "topics/unity-gateway", "reason": "new"},
                {"session_id": quick, "page_path": None, "reason": "quick"},
            ]
        }

    result = route_sessions(store, chat, since=_timestamp(3))

    assert result == {
        "sessions": 3,
        "routed": 3,
        "to_none": 1,
        "new_topics": ["topics/unity-gateway"],
        "invalid": 0,
        "rejected_unsupported": 0,
        "error": None,
    }
    assert calls[0][0].startswith("# Route sessions to wiki topics")
    assert [item["path"] for item in calls[0][1]["candidates"]] == [
        "projects/unity",
        "topics/agent-atlas",
    ]
    assert sorted(item["session_id"] for item in calls[0][1]["sessions"]) == sorted([atlas, unity, quick])
    assert calls[0][2]["properties"]["routes"]["items"]["properties"]["page_path"]["type"] == [
        "string",
        "null",
    ]
    with store.connection() as conn:
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT session_id, page_path, origin FROM session_topics"
            )
        }
        targets = session_targets(conn, home=HOME)
    assert rows == {
        atlas: ("topics/agent-atlas", "local-curator-router"),
        unity: ("topics/unity-gateway", "local-curator-router"),
        quick: (None, "local-curator-router"),
    }
    assert targets == {
        atlas: "topics/agent-atlas",
        unity: "topics/unity-gateway",
        quick: None,
    }
    with store.connection() as conn:
        # Routing stamps the real time, so the backlog must use the real clock too.
        backlog = load_curation_backlog(conn, home=HOME, now=datetime.now(timezone.utc))
    assert {item["living_page"] for item in backlog} == {
        "topics/unity-gateway",
        "topics/agent-atlas",
    }
    assert all(item["new_sessions"] == 1 for item in backlog)


def test_route_sessions_skips_invalid_routes(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/valid", "Valid", {"summary": "s", "body": "b"})
    (folder, email, home, project, bad_slug) = _topic_routes(
        store,
        ("folder", "email", "home", "project", "bad-slug"),
    )

    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {
            "routes": [
                {"session_id": "missing", "page_path": "topics/valid", "reason": "unknown"},
                {"session_id": folder, "page_path": "topics/code", "reason": "folder"},
                {"session_id": email, "page_path": "topics/emails", "reason": "folder"},
                {"session_id": home, "page_path": "topics/home", "reason": "folder"},
                {"session_id": project, "page_path": "projects/x", "reason": "not candidate"},
                {"session_id": bad_slug, "page_path": "Topics/Bad Slug", "reason": "bad"},
            ]
        }

    with store.connection() as conn:
        before = set(unrouted_sessions(conn, since=_timestamp(2), home=HOME))
    result = route_sessions(store, chat, since=_timestamp(2))
    with store.connection() as conn:
        after = set(unrouted_sessions(conn, since=_timestamp(2), home=HOME))

    assert result["sessions"] == 5
    assert result["routed"] == 0
    assert result["to_none"] == 0
    assert result["new_topics"] == []
    assert result["invalid"] == 6
    assert result["error"] is None
    assert before == after


def test_route_sessions_routes_empty_session_without_chat(tmp_path: Path):
    store = _store(tmp_path)
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id="empty",
            user_id="user",
            workspace=str(HOME / "code"),
            updated_at=_timestamp(1),
            events=[],
        )
    )
    with store.connection(write=True) as conn:
        session_id = conn.execute("SELECT session_id FROM sessions").fetchone()[0]

    def chat(*_args: Any) -> dict[str, Any]:
        raise AssertionError("chat should not be called")

    result = route_sessions(store, chat, since=_timestamp(2))

    assert result == {
        "sessions": 1,
        "routed": 1,
        "to_none": 1,
        "new_topics": [],
        "invalid": 0,
        "rejected_unsupported": 0,
        "error": None,
    }
    with store.connection() as conn:
        row = conn.execute(
            "SELECT page_path, origin FROM session_topics WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    assert tuple(row) == (None, "local-curator-router")


def test_route_sessions_retries_once_and_reports_failure(tmp_path: Path):
    store = _store(tmp_path)
    _topic_routes(store, ("one", "two"))
    attempts = 0

    def succeeding(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        assert attempts == 2
        return {"routes": []}

    result = route_sessions(store, succeeding, since=_timestamp(2))
    assert result["error"] is None

    def failing(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("model unavailable")

    failure = route_sessions(store, failing, since=_timestamp(2))
    assert failure["error"] == "model unavailable"
    with store.connection() as conn:
        assert conn.execute(
            "SELECT count(*) FROM session_topics WHERE origin = 'local-curator-router'"
        ).fetchone()[0] == 0


def test_route_sessions_dry_run_writes_nothing(tmp_path: Path):
    store = _store(tmp_path)
    (session_id,) = _topic_routes(store, ("dry",))

    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {"routes": [{"session_id": session_id, "page_path": "topics/dry", "reason": "ok"}]}

    result = route_sessions(store, chat, since=_timestamp(2), dry_run=True)

    assert result["routed"] == 1
    assert result["new_topics"] == ["topics/dry"]
    with store.connection() as conn:
        assert conn.execute("SELECT count(*) FROM session_topics").fetchone()[0] == 0


def test_routed_time_counts_as_new_evidence(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/agent-atlas", "Agent Atlas", {"summary": "a", "body": "b"})
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE pages SET updated_at = ? WHERE path = 'topics/agent-atlas'",
            (NOW.isoformat(),),
        )
    session_id = _ingest(
        store,
        "routed-at",
        str(HOME / "code"),
        (NOW - timedelta(hours=1)).isoformat(),
    )
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, 'topics/agent-atlas', 'local-curator-router', ?)",
            (session_id, (NOW + timedelta(hours=1)).isoformat()),
        )
        targets = session_targets(conn, home=HOME)
        assert targets[session_id] == "topics/agent-atlas"
    with store.connection() as conn:
        result = load_curation_backlog(
            conn,
            now=NOW + timedelta(hours=2),
            home=HOME,
        )
    assert result[0]["new_sessions"] == 1

    item = {
        "project": "agent-atlas",
        "living_page": "topics/agent-atlas",
        "new_sessions": 1,
        "last_session_at": (NOW + timedelta(hours=1)).isoformat(),
        "pages": ["topics/agent-atlas"],
        "last_page_update": NOW.isoformat(),
    }
    with store.connection(write=True) as conn:
        built = build_request(conn, item)
    assert built is not None
    assert built["request"]["evidence"][0]["text"] == "routed-at content"
    assert built["newest_evidence_at"] == (NOW + timedelta(hours=1)).isoformat()


def test_run_curator_since_days_widens_the_routing_window(tmp_path: Path):
    # A backfilled meeting note is older than the default window and would never route.
    store = _store(tmp_path)
    now = datetime.now(timezone.utc)
    old = _ingest(store, "acme-old-meeting", "", (now - timedelta(days=12)).isoformat())

    def chat(prompt: str, request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        if prompt.startswith("# Route sessions"):
            sessions = [session["session_id"] for session in request["sessions"]]
            return {
                "routes": [
                    {"session_id": session, "page_path": "topics/acme", "reason": "r"}
                    for session in sessions
                ]
            }
        return {"proposals": []}

    default = run_curator(tmp_path / "wikibricks.db", chat=chat, dry_run=True)
    widened = run_curator(tmp_path / "wikibricks.db", chat=chat, dry_run=True, since_days=30)

    assert default["routing"]["sessions"] == 0
    assert widened["routing"]["sessions"] == 1
    assert widened["routing"]["new_topics"] == ["topics/acme"]
    assert old


def test_run_curator_routes_before_backlog_and_hides_routing_errors(tmp_path: Path):
    store = _store(tmp_path)
    # run_curator routes the last 7 days of the real clock, so date the data from it.
    now = datetime.now(timezone.utc)

    def recent(hours: int) -> str:
        return (now - timedelta(hours=hours)).isoformat()

    store.write_page("topics/agent-atlas", "Agent Atlas", {"summary": "a", "body": "b"})
    with store.connection(write=True) as conn:
        conn.execute(
            "UPDATE pages SET updated_at = ? WHERE path = 'topics/agent-atlas'",
            (recent(5),),
        )
    routed = _ingest(store, "routed", str(HOME / "code"), recent(4))
    _ingest(store, "router", str(HOME / "code"), recent(1))
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, 'topics/agent-atlas', 'manual', ?)",
            (routed, recent(3)),
        )
    calls = 0

    def chat(prompt: str, request: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if prompt.startswith("# Route sessions"):
            raise RuntimeError("router temporarily unavailable")
        return {"proposals": []}

    result = run_curator(tmp_path / "wikibricks.db", chat=chat)

    assert calls == 3
    assert result["errors"] == 0
    assert result["routing"]["error"] == "router temporarily unavailable"
    assert result["routing"]["sessions"] == 1
    assert result["routing"]["invalid"] == 0
    assert result["projects"][0]["status"] == "no_changes"
    with store.connection() as conn:
        assert conn.execute(
            "SELECT count(*) FROM session_topics WHERE origin = 'local-curator-router'"
        ).fetchone()[0] == 0


def test_pages_named_after_a_container_folder_are_not_candidates(tmp_path: Path):
    # The live store already has a `topics/emails` page from before routing existed.
    store = _store(tmp_path)
    store.write_page("topics/emails", "Emails", {"summary": "mixed", "body": "Unrelated work."})
    store.write_page("topics/agent-atlas", "Agent Atlas", {"summary": "s", "body": "Page."})
    email = _ingest(store, "email-session", "/Users/u/work/50-communications/emails", _timestamp(1))
    seen: dict[str, Any] = {}

    def chat(_prompt: str, request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        seen["candidates"] = [candidate["path"] for candidate in request["candidates"]]
        return {"routes": [{"session_id": email, "page_path": "topics/emails", "reason": "folder"}]}

    result = route_sessions(store, chat, since=NOW - timedelta(days=7))

    assert seen["candidates"] == ["topics/agent-atlas"]
    assert result["invalid"] == 1
    with store.connection() as conn:
        assert email in unrouted_sessions(conn, since=NOW - timedelta(days=7))


def test_generated_id_pages_are_neither_candidates_nor_new_topics(tmp_path: Path):
    # A page named after a per-run folder is a routing accident, not a topic to reuse.
    store = _store(tmp_path)
    store.write_page("topics/1a13ba27c13463d1", "Run", {"summary": "junk", "body": "Run folder."})
    store.write_page("topics/agent-atlas", "Agent Atlas", {"summary": "s", "body": "Page."})
    existing = _ingest(store, "existing-run", str(HOME / "inbox-agent-runs" / "1a13ba27c13463d1"))
    invented = _ingest(store, "invented-run", str(HOME / "inbox-agent-runs" / "1a13a3685c114886"))
    seen: dict[str, Any] = {}

    def chat(_prompt: str, request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        seen["candidates"] = [candidate["path"] for candidate in request["candidates"]]
        return {
            "routes": [
                {"session_id": existing, "page_path": "topics/1a13ba27c13463d1", "reason": "folder"},
                {"session_id": invented, "page_path": "topics/1a13a3685c114886", "reason": "folder"},
            ]
        }

    result = route_sessions(store, chat, since=NOW - timedelta(days=7))

    assert seen["candidates"] == ["topics/agent-atlas"]
    assert result["routed"] == 0
    assert result["invalid"] == 2
    assert result["new_topics"] == []
    with store.connection() as conn:
        unrouted = set(unrouted_sessions(conn, since=NOW - timedelta(days=7), home=HOME))
    assert unrouted == {existing, invented}


def test_router_excerpt_reaches_past_a_long_attendee_line(tmp_path: Path):
    # A large meeting's notes open with every attendee on one line.
    store = _store(tmp_path)
    attendees = " ".join(f"Person{index} Surname" for index in range(150))
    store.ingest_session(
        SessionRecord(
            harness="meeting-notes",
            external_id="bug-bash",
            user_id="user",
            updated_at=_timestamp(1),
            events=[
                SessionEvent(
                    "0",
                    "user",
                    f"Unity Gateway Bug Bash\n\n\nOct 13, 2026\n{attendees}\n\n\n"
                    "The team tested service policies on the gateway.\n",
                )
            ],
        )
    )
    seen: dict[str, Any] = {}

    def chat(_prompt: str, request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        seen["text"] = request["sessions"][0]["text"]
        return {"routes": []}

    route_sessions(store, chat, since=NOW - timedelta(days=7))

    assert "tested service policies" in seen["text"]
    assert len(seen["text"]) <= 600


def test_routed_topics_without_a_page_are_candidates(tmp_path: Path):
    # The curator writes a page for a routed topic later; until then the router must still reuse it.
    store = _store(tmp_path)
    store.write_page("topics/retired", "Retired", {"summary": "s", "body": "Old."})
    earlier = _ingest(store, "contoso-sync", "", _timestamp(30))
    retired = _ingest(store, "retired-session", "", _timestamp(30))
    with store.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO session_topics(session_id, page_path, origin, created_at) "
            "VALUES (?, ?, 'local-curator-router', ?)",
            [(earlier, "topics/contoso", _timestamp(29)), (retired, "topics/retired", _timestamp(29))],
        )
        conn.execute("UPDATE pages SET status = 'superseded' WHERE path = 'topics/retired'")
    later = _ingest(store, "contoso-deep-dive", "", _timestamp(1))
    seen: dict[str, Any] = {}

    def chat(_prompt: str, request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        seen["candidates"] = {candidate["path"]: candidate for candidate in request["candidates"]}
        return {"routes": [{"session_id": later, "page_path": "topics/contoso", "reason": "same account"}]}

    result = route_sessions(store, chat, since=NOW - timedelta(days=7))

    assert set(seen["candidates"]) == {"topics/contoso"}
    assert "contoso-sync content" in seen["candidates"]["topics/contoso"]["summary"]
    assert result["routed"] == 1
    assert result["new_topics"] == []


def test_unrouted_sessions_orders_newest_first(tmp_path: Path):
    store = _store(tmp_path)
    oldest = _ingest(store, "oldest", str(HOME / "code"), _timestamp(4))
    newest = _ingest(store, "newest", str(HOME / "code"), _timestamp(1))
    middle = _ingest(store, "middle", str(HOME / "code"), _timestamp(2))

    with store.connection() as conn:
        ordered = unrouted_sessions(conn, since=_timestamp(6), home=HOME)

    assert ordered == [newest, middle, oldest]


def test_route_sessions_rejects_superseded_page_as_new_topic(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/retired", "Retired", {"summary": "s", "body": "Old."})
    with store.connection(write=True) as conn:
        conn.execute("UPDATE pages SET status = 'superseded' WHERE path = 'topics/retired'")
    session_id = _ingest(store, "recent-session", str(HOME / "code"), _timestamp(1))

    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {
            "routes": [
                {"session_id": session_id, "page_path": "topics/retired", "reason": "old name"}
            ]
        }

    result = route_sessions(store, chat, since=NOW - timedelta(days=7))

    assert result["routed"] == 0
    assert result["invalid"] == 1
    assert result["new_topics"] == []


def test_project_resolver_keeps_same_basename_repos_and_servers_distinct(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from wikibricks.adapters.omnigent_export import export_to_session
    from wikibricks.projects import (
        list_projects,
        list_unfiled_sessions,
        move_session_project,
        register_project,
        resolve_project,
    )

    store = _store(tmp_path)
    store.write_page("topics/api", "API", {"summary": "Generic API page", "body": "Body"})
    repo_a = "/repos/team-a/api"
    repo_b = "/repos/team-b/api"
    s_a = _ingest(store, "repo-a-1", repo_a, _timestamp(1))
    s_b = _ingest(store, "repo-b-1", repo_b, _timestamp(1))
    s_generic = _ingest(store, "generic-1", str(HOME / "code"), _timestamp(1))
    s_missing = _ingest(store, "missing-1", "", _timestamp(1))

    # Two Omnigent servers with identical project label and identical project_id.
    for idx, server in enumerate(("https://server-a.invalid", "https://server-b.invalid"), start=1):
        lines = [
            (
                '{"record_type":"session_meta","id":"og-' + str(idx) + '",'
                '"harness":"claude-native","workspace":"/tmp/work","created_at":1790447500,'
                '"updated_at":1790447520,"title":"Server ' + str(idx) + '","archived":false,'
                '"agent_name":"Claude","project_id":"proj-1","project_name":"Example API"}'
            ),
            '{"record_type":"item","id":"u1","type":"message","role":"user","content":"hello"}',
        ]
        record = export_to_session(lines, user_id="user", server=server)
        assert record is not None
        assert record.harness == "omnigent"
        assert record.metadata["omnigent_harness"] == "claude-native"
        assert record.metadata["omnigent_project_id"] == "proj-1"
        assert record.metadata["omnigent_project_name"] == "Example API"
        store.ingest_session(record)

    # Configured workspace with boundary test: /work/api vs /work/api-v2
    register_project(
        store,
        project_key="configured-api",
        label="Configured API",
        workspace_root="/work/api",
        topic_path="topics/configured-api",
    )

    # Never infer from the process working directory.
    cwd_dir = tmp_path / "cwd-project"
    cwd_dir.mkdir()
    register_project(
        store,
        project_key="cwd-project",
        label="CWD Project",
        workspace_root=str(cwd_dir),
    )
    monkeypatch.chdir(cwd_dir)

    with store.connection() as conn:
        no_hint = resolve_project(conn, home=HOME)
        assert no_hint.status == "unknown"
        assert no_hint.project_key is None
        assert no_hint.reason == "missing_project_hint"

        # Two repos named `api` get distinct opaque keys and do not collapse into topics/api.
        res_a = resolve_project(conn, workspace=repo_a, home=HOME)
        res_b = resolve_project(conn, workspace=repo_b, home=HOME)
        assert res_a.status == "resolved"
        assert res_b.status == "resolved"
        assert res_a.project_key != res_b.project_key
        assert res_a.project_key != "api"
        assert res_b.project_key != "api"
        assert res_a.label == "api"
        assert res_b.label == "api"

        # Shared display label `api` is ambiguous.
        amb_api = resolve_project(conn, project="api", home=HOME)
        assert amb_api.status == "ambiguous"
        assert amb_api.ambiguous is True
        assert amb_api.project_key is None
        assert len(amb_api.candidates) >= 2

        # Two servers with the same project label remain distinct.
        og_a = resolve_project(
            conn,
            omnigent_server="https://server-a.invalid",
            omnigent_project_id="proj-1",
            home=HOME,
        )
        og_b = resolve_project(
            conn,
            omnigent_server="https://server-b.invalid",
            omnigent_project_id="proj-1",
            home=HOME,
        )
        assert og_a.status == "resolved"
        assert og_b.status == "resolved"
        assert og_a.project_key != og_b.project_key
        assert og_a.reason == "omnigent_project_id"
        assert og_a.label == "Example API"
        assert og_b.label == "Example API"

        amb_og = resolve_project(conn, project="Example API", home=HOME)
        assert amb_og.status == "ambiguous"
        assert amb_og.reason == "ambiguous_label"
        assert {c.project_key for c in amb_og.candidates} == {og_a.project_key, og_b.project_key}

        missing_server = resolve_project(conn, omnigent_project_id="proj-1", home=HOME)
        assert missing_server.status == "ambiguous"
        assert missing_server.reason == "missing_omnigent_server"

        # Path boundary checks: /work/api/sub matches, /work/api-v2 does not.
        inside = resolve_project(conn, workspace="/work/api/services/auth", home=HOME)
        sibling = resolve_project(conn, workspace="/work/api-v2", home=HOME)
        assert inside.status == "resolved"
        assert inside.project_key == "configured-api"
        assert inside.reason == "configured_workspace"
        assert sibling.project_key != "configured-api"

        # Generic folder is ambiguous/unfiled.
        generic_res = resolve_project(conn, workspace=str(HOME / "code"), home=HOME)
        assert generic_res.ambiguous is True
        assert generic_res.project_key is None
        assert generic_res.reason == "generic_workspace"

        # Conflicting hints are ambiguous unless explicitly disambiguated.
        conflict = resolve_project(
            conn,
            omnigent_server="https://server-a.invalid",
            omnigent_project_id="proj-1",
            workspace="/work/api",
            home=HOME,
        )
        assert conflict.status == "ambiguous"
        assert conflict.reason == "conflicting_hints"
        assert {c.project_key for c in conflict.candidates} == {
            og_a.project_key,
            "configured-api",
        }

        disambiguated = resolve_project(
            conn,
            project="configured-api",
            omnigent_server="https://server-a.invalid",
            omnigent_project_id="proj-1",
            workspace="/work/api",
            home=HOME,
        )
        assert disambiguated.status == "resolved"
        assert disambiguated.project_key == "configured-api"
        assert disambiguated.reason == "explicit_key"

        # Unfiled sessions are discoverable without contaminating projects.
        unfiled_ids = {row["session_id"] for row in list_unfiled_sessions(conn, home=HOME)}
        assert {s_generic, s_missing}.issubset(unfiled_ids)
        assert s_a not in unfiled_ids
        assert s_b not in unfiled_ids
        assert len(list_projects(conn, home=HOME)) >= 5

    # Explicit project move updates association without touching event history or outbox.
    outbox_before = store.outbox_count()
    versions_before = store.session_event_versions("test-harness", "repo-a-1", "0")
    move_session_project(store, s_a, "configured-api")
    assert store.outbox_count() == outbox_before
    assert store.session_event_versions("test-harness", "repo-a-1", "0") == versions_before
    with store.connection() as conn:
        moved = resolve_project(conn, session_id=s_a, home=HOME)
        assert moved.status == "resolved"
        assert moved.project_key == "configured-api"
        assert moved.reason == "explicit_session_assignment"

    # Server-side project move on re-import updates association even with identical events.
    og_versions_before = store.session_event_versions("omnigent", "og-1", "u1")
    outbox_before_og = store.outbox_count()
    moved_lines = [
        (
            '{"record_type":"session_meta","id":"og-1",'
            '"harness":"claude-native","workspace":"/tmp/work","created_at":1790447500,'
            '"updated_at":1790447520,"title":"Server 1","archived":false,'
            '"agent_name":"Claude","project_id":"proj-2","project_name":"Moved API"}'
        ),
        '{"record_type":"item","id":"u1","type":"message","role":"user","content":"hello"}',
    ]
    moved_record = export_to_session(
        moved_lines,
        user_id="user",
        server="https://server-a.invalid",
    )
    assert moved_record is not None
    ingest_res = store.ingest_session(moved_record)
    assert (ingest_res.created_events, ingest_res.updated_events, ingest_res.unchanged_events) == (
        0,
        0,
        1,
    )
    assert store.session_event_versions("omnigent", "og-1", "u1") == og_versions_before
    assert store.outbox_count() == outbox_before_og
    with store.connection() as conn:
        og1_sid = conn.execute(
            "SELECT session_id FROM sessions WHERE harness = 'omnigent' AND external_id = 'og-1'"
        ).fetchone()[0]
        res_moved = resolve_project(conn, session_id=og1_sid, home=HOME)
        assert res_moved.status == "resolved"
        assert res_moved.project_key != og_a.project_key
        assert res_moved.label == "Moved API"


def _transcript_session(store: SQLiteStore, external_id: str, text: str) -> str:
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id=external_id,
            user_id="user",
            workspace=str(HOME / "code"),
            updated_at=_timestamp(1),
            events=[SessionEvent("0", "user", text)],
        )
    )
    with store.connection(write=True) as conn:
        return conn.execute(
            "SELECT session_id FROM sessions WHERE external_id = ?", (external_id,)
        ).fetchone()[0]


def _route_one(store: SQLiteStore, session_id: str, page_path: str | None) -> dict[str, Any]:
    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {"routes": [{"session_id": session_id, "page_path": page_path, "reason": "r"}]}

    return route_sessions(store, chat, since=_timestamp(2))


def _stored_routes(store: SQLiteStore) -> list[tuple[str, str | None]]:
    with store.connection() as conn:
        return [
            tuple(row)
            for row in conn.execute("SELECT session_id, page_path FROM session_topics")
        ]


def test_route_sessions_rejects_a_route_the_session_text_does_not_support(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/wikibricks", "WikiBricks", {"summary": "s", "body": "b"})
    session_id = _transcript_session(
        store, "acme-call", "Meeting with Acme about their data platform rollout. " * 30
    )

    result = _route_one(store, session_id, "topics/wikibricks")

    assert result["routed"] == 0
    assert result["rejected_unsupported"] == 1
    assert result["invalid"] == 0
    assert result["new_topics"] == []
    assert _stored_routes(store) == []


def test_route_sessions_accepts_a_route_supported_beyond_the_excerpt(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/acme-gbg", "Acme GBG", {"summary": "s", "body": "b"})
    # The model sees only the first 600 characters; the check reads the full text.
    session_id = _transcript_session(store, "gbg-call", ("filler line\n" * 100) + "the gbg rollout")

    result = _route_one(store, session_id, "topics/acme-gbg")

    assert result["routed"] == 1
    assert result["rejected_unsupported"] == 0
    assert _stored_routes(store) == [(session_id, "topics/acme-gbg")]


def test_route_sessions_support_check_is_case_insensitive(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/acme-gbg", "Acme GBG", {"summary": "s", "body": "b"})
    session_id = _transcript_session(store, "shout", "STATUS OF THE GBG WORK")

    result = _route_one(store, session_id, "topics/acme-gbg")

    assert result["routed"] == 1
    assert result["rejected_unsupported"] == 0


def test_route_sessions_null_route_is_never_rejected(tmp_path: Path):
    store = _store(tmp_path)
    session_id = _transcript_session(store, "chat", "Unrelated small talk")

    result = _route_one(store, session_id, None)

    assert result["routed"] == 1
    assert result["to_none"] == 1
    assert result["rejected_unsupported"] == 0
    assert _stored_routes(store) == [(session_id, None)]


def test_route_sessions_accepts_a_target_with_only_stopword_tokens(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/code-review", "Code Review", {"summary": "s", "body": "b"})
    store.write_page("topics/meeting-notes", "Meeting Notes", {"summary": "s", "body": "b"})
    first = _transcript_session(store, "first", "nothing relevant here")
    second = _transcript_session(store, "second", "nothing relevant here either")

    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {
            "routes": [
                {"session_id": first, "page_path": "topics/code-review", "reason": "r"},
                {"session_id": second, "page_path": "topics/meeting-notes", "reason": "r"},
            ]
        }

    result = route_sessions(store, chat, since=_timestamp(2))

    assert result["routed"] == 2
    assert result["rejected_unsupported"] == 0


def test_route_sessions_applies_the_support_check_to_new_topics(tmp_path: Path):
    store = _store(tmp_path)
    unsupported = _transcript_session(store, "other", "Planning the offsite for next spring")
    supported = _transcript_session(store, "gbg", "Kickoff for the Acme gbg migration")

    def chat(_prompt: str, _request: dict[str, Any], _schema: dict[str, Any]) -> dict[str, Any]:
        return {
            "routes": [
                {"session_id": unsupported, "page_path": "topics/acme-gbg", "reason": "r"},
                {"session_id": supported, "page_path": "topics/acme-gbg", "reason": "r"},
            ]
        }

    result = route_sessions(store, chat, since=_timestamp(2))

    assert result["routed"] == 1
    assert result["rejected_unsupported"] == 1
    assert result["new_topics"] == ["topics/acme-gbg"]
    assert _stored_routes(store) == [(supported, "topics/acme-gbg")]


def test_route_sessions_counts_the_session_title_as_support(tmp_path: Path):
    store = _store(tmp_path)
    store.write_page("topics/acme-gbg", "Acme GBG", {"summary": "s", "body": "b"})
    # Meeting transcripts often name the topic only in the title, never in the spoken text.
    store.ingest_session(
        SessionRecord(
            harness="test-harness",
            external_id="titled-call",
            user_id="user",
            workspace=str(HOME / "code"),
            updated_at=_timestamp(1),
            events=[SessionEvent("0", "user", "We walked through the backlog items. " * 20)],
            metadata={"title": "GBG backlog refinement"},
        )
    )
    with store.connection() as conn:
        session_id = conn.execute(
            "SELECT session_id FROM sessions WHERE external_id = 'titled-call'"
        ).fetchone()[0]

    result = _route_one(store, session_id, "topics/acme-gbg")

    assert result["routed"] == 1
    assert result["rejected_unsupported"] == 0
