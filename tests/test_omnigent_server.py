"""End-to-end contract tests for Omnigent server import and capture staleness."""

from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest

from wikibricks import cli, mcp_server
from wikibricks.adapters.omnigent_export import export_to_session
from wikibricks.config import load_config
from wikibricks.maintenance import check_database
from wikibricks.omnigent_server import list_sessions
from wikibricks.storage.sqlite_store import SQLiteStore


def _lines(session_id: str, updated_at: int, *, user_text: str = "hello") -> list[str]:
    meta = {
        "record_type": "session_meta",
        "id": session_id,
        "harness": "claude-native",
        "workspace": "/tmp/project",
        "created_at": updated_at - 10,
        "updated_at": updated_at,
        "title": f"Session {session_id}",
        "kind": "default",
        "sub_agent_name": None,
        "parent_session_id": None,
        "archived": False,
        "agent_name": "Claude",
    }
    user = {
        "record_type": "item",
        "id": f"{session_id}-user",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": user_text}],
        "created_at": updated_at - 5,
    }
    assistant = {
        "record_type": "item",
        "id": f"{session_id}-assistant",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Hi"}],
        "created_at": updated_at,
    }
    return [json.dumps(value) for value in (meta, user, assistant)]


def _sample_lines() -> list[str]:
    return [
        json.dumps(
            {
                "record_type": "session_meta",
                "id": "2567687242045784",
                "harness": "claude-native",
                "workspace": "/Users/x/project",
                "created_at": 1790447502,
                "updated_at": 1790447524,
                "title": "Model name inquiry",
                "sub_agent_name": None,
                "parent_session_id": None,
                "archived": False,
                "agent_name": "Claude",
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "resource",
                "type": "resource_event",
                "event_type": "session.resource.created",
                "created_at": 1790447506,
                "resource_type": "terminal",
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "user",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "what is your exact model name"}],
                "created_at": 1790447516,
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "assistant",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "I am Claude"}],
                "created_at": 1790447524,
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "call",
                "type": "function_call",
                "name": "Bash",
                "call_id": "c1",
                "arguments": '{"command":"ls"}',
                "created_at": 1790447530,
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "result",
                "type": "function_call_output",
                "call_id": "c1",
                "output": "README.md",
                "created_at": 1790447531,
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "reasoning",
                "type": "reasoning",
                "content": [{"type": "reasoning_text", "text": "private"}],
                "created_at": 1790447524,
            }
        ),
    ]


def test_export_to_session_contract() -> None:
    record = export_to_session(_sample_lines(), user_id="user", server="https://example.invalid")

    assert record is not None
    assert record.harness == "omnigent"
    assert record.external_id == "2567687242045784"
    assert record.agent == "Claude"
    assert record.workspace == "/Users/x/project"
    assert record.started_at == "2026-09-26T18:31:42+00:00"
    assert record.updated_at == "2026-09-26T18:32:04+00:00"
    assert record.metadata == {
        "title": "Model name inquiry",
        "omnigent_harness": "claude-native",
        "omnigent_server": "https://example.invalid",
    }
    assert [event.kind for event in record.events] == [
        "lifecycle",
        "user",
        "assistant",
        "tool_call",
        "tool_result",
    ]
    assert record.events[3].metadata == {"tool_name": "Bash", "call_id": "c1"}


@pytest.mark.parametrize(
    "field",
    ["sub_agent_name", "parent_session_id"],
)
def test_export_skips_sub_agents_and_archived(field: str) -> None:
    lines = _lines("skip", 100)
    meta = json.loads(lines[0])
    meta[field] = "parent" if field == "parent_session_id" else "child"
    meta["archived"] = field == "sub_agent_name"
    lines[0] = json.dumps(meta)

    assert export_to_session(lines, user_id="user", server="server") is None


def test_export_skips_without_user_message() -> None:
    lines = _lines("assistant-only", 100, user_text="")

    assert export_to_session(lines, user_id="user", server="server") is None


class _ListServer(BaseHTTPRequestHandler):
    responses: list[dict[str, Any]] = []
    authorization: str | None = None

    def do_GET(self) -> None:
        _ListServer.authorization = self.headers.get("Authorization")
        after = "second" if "after=first" in self.path else ""
        body = json.dumps(self.responses[1] if after == "second" else self.responses[0]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return None


def test_list_sessions_paginates() -> None:
    server = HTTPServer(("127.0.0.1", 0), _ListServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _ListServer.responses = [
        {"object": "list", "data": [{"id": "first"}], "last_id": "first", "has_more": True},
        {"object": "list", "data": [{"id": "second"}], "last_id": "second", "has_more": False},
    ]
    from wikibricks.omnigent_server import list_sessions

    try:
        result = list_sessions(f"http://127.0.0.1:{server.server_port}", "secret")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert result == [{"id": "first"}, {"id": "second"}]
    assert _ListServer.authorization == "Bearer secret"


def test_cli_import_is_idempotent_and_advances_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "wikibricks.db"
    sessions = [
        {"id": "a", "updated_at": 1000},
        {"id": "b", "updated_at": 1100},
    ]

    page = {
        "object": "list",
        "data": sessions,
        "last_id": "b",
        "has_more": False,
    }
    server = HTTPServer(("127.0.0.1", 0), _ListServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server_url = f"http://127.0.0.1:{server.server_port}"
    _ListServer.responses = [page]

    def fake_export(server_name: str, session_id: str, *, runner: Any = None) -> list[str]:
        lines = _lines(
            session_id,
            next(item["updated_at"] for item in sessions if item["id"] == session_id),
        )

        def fake_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            output = Path(args[args.index("-o") + 1])
            output.write_text("\n".join(lines), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0)

        from wikibricks import omnigent_server

        return omnigent_server.export_session(server_name, session_id, runner=fake_runner)

    monkeypatch.setattr(
        cli,
        "list_sessions",
        lambda name, token, *, opener=None: list_sessions(name, token, opener=opener or urlopen),
    )
    monkeypatch.setattr(cli, "export_session", fake_export)
    monkeypatch.setenv("WIKIBRICKS_OMNIGENT_TOKEN", "token")

    parser = cli.build_parser(load_config(home=tmp_path, environ={}))
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["import", "omnigent-server", "--help"])
    assert exit_info.value.code == 0

    try:
        first = _run_capture(database, 2, 0, server=server_url)
        store = SQLiteStore(database)
        assert store.get_sync_cursor(f"omnigent-server:{server_url}") == {
            "id": "b",
            "updated_at": 1100,
        }
        sessions[1]["updated_at"] = 1101
        third = _run_capture(database, 1, 0, expected_scanned=1, server=server_url)
        assert store.get_sync_cursor(f"omnigent-server:{server_url}") == {
            "id": "b",
            "updated_at": 1101,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert third["imported"] == 1
    assert first["imported"] == 2


def _run_capture(
    database: Path,
    expected_imported: int,
    expected_errors: int,
    *,
    expected_scanned: int = 2,
    server: str = "https://example.invalid",
) -> dict[str, Any]:
    result = cli.import_omnigent_server(
        database_url=database,
        server=server,
        profile="unused",
        user_id="user",
    )
    assert result == {
        "scanned": expected_scanned,
        "imported": expected_imported,
        "skipped": 0,
        "errors": expected_errors,
    }
    return result


def test_cli_export_failure_preserves_cursor(tmp_path: Path) -> None:
    monkeypatch = pytest.MonkeyPatch()
    database = tmp_path / "failure.db"
    sessions = [{"id": "a", "updated_at": 1000}, {"id": "b", "updated_at": 1100}]

    monkeypatch.setattr(cli, "list_sessions", lambda *args, **kwargs: list(sessions))
    monkeypatch.setattr(
        cli,
        "export_session",
        lambda server, session_id, *, runner=None: (
            _lines("a", 1000)
            if session_id == "a"
            else (_ for _ in ()).throw(RuntimeError("export failed"))
        ),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: "token")
    cli.import_omnigent_server(
        database_url=database,
        server="https://example.invalid",
        profile="unused",
        user_id="user",
    )

    cursor = SQLiteStore(database).get_sync_cursor("omnigent-server:https://example.invalid")
    assert cursor == {"id": "a", "updated_at": 1000}
    monkeypatch.setattr(
        cli,
        "export_session",
        lambda server, session_id, *, runner=None: _lines(
            session_id, next(item["updated_at"] for item in sessions if item["id"] == session_id)
        ),
    )

    result = cli.import_omnigent_server(
        database_url=database,
        server="https://example.invalid",
        profile="unused",
        user_id="user",
    )

    assert result == {"scanned": 1, "imported": 1, "skipped": 0, "errors": 0}
    assert SQLiteStore(database).get_sync_cursor("omnigent-server:https://example.invalid") == {
        "id": "b",
        "updated_at": 1100,
    }


def test_capture_staleness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "capture.db"
    store = SQLiteStore(database)
    store.migrate()
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(database))

    def index_warnings() -> list[dict[str, Any]]:
        result = mcp_server.dispatch_tool("wiki_index", {}, tools=mcp_server._build_tools())
        return [item for item in result if item.get("page_type") == "warning"]

    assert check_database(database)["capture_stale"] is True
    record = export_to_session(_lines("fresh", 1000), user_id="user", server="https://s")
    assert record is not None
    store.ingest_session(record)

    report = check_database(database)
    assert report["ok"] is True
    assert report["capture_stale"] is False
    assert report["capture"]["age_hours"] < 1
    assert index_warnings() == []

    with store.connection(write=True) as connection:
        connection.execute("UPDATE sessions SET updated_at = datetime('now', '-3 days')")

    report = check_database(database)
    assert report["ok"] is True
    assert report["capture_stale"] is True
    assert index_warnings()[0]["path"] == "_meta/capture-status"


def test_cli_import_includes_sessions_updated_in_the_cursor_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "same-second.db"
    listed = [{"id": "a", "updated_at": 500}]
    monkeypatch.setattr(cli, "resolve_token", lambda profile: "token")
    monkeypatch.setattr(cli, "list_sessions", lambda *args, **kwargs: list(listed))
    monkeypatch.setattr(
        cli,
        "export_session",
        lambda server, session_id, **kwargs: _lines(session_id, 500),
    )

    def run() -> dict[str, int]:
        return cli.import_omnigent_server(
            database_url=database, server="https://s", profile="p", user_id="user"
        )

    assert run()["imported"] == 1
    listed.append({"id": "b", "updated_at": 500})
    assert run()["imported"] == 1
    assert run()["scanned"] == 0


def test_export_handles_string_content_output_text_and_missing_item_ids() -> None:
    lines = [
        json.dumps(
            {
                "record_type": "session_meta",
                "id": "sess-1",
                "harness": "claude-native",
                "workspace": "/tmp/project",
                "created_at": 1790447500,
                "updated_at": 1790447510,
                "archived": False,
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "type": "message",
                "role": "user",
                "content": "plain string question",
            }
        ),
        json.dumps(
            {
                "record_type": "item",
                "id": "",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "output_text": "direct output_text answer"}],
            }
        ),
    ]

    record = export_to_session(lines, user_id="user", server="https://s")

    assert record is not None
    assert [(e.external_id, e.kind, e.content) for e in record.events] == [
        ("item-0", "user", "plain string question"),
        ("item-1", "assistant", "direct output_text answer"),
    ]


def test_list_sessions_bounded_early_cutoff_requires_verified_descending_order() -> None:
    import io
    import urllib.error

    from wikibricks.omnigent_server import list_sessions_bounded

    pages_desc = {
        None: {
            "data": [{"id": "s3", "updated_at": 300}, {"id": "s2", "updated_at": 200}],
            "last_id": "s2",
            "has_more": True,
        },
        "s2": {
            "data": [{"id": "s1", "updated_at": 100}],
            "last_id": "s1",
            "has_more": False,
        },
    }

    def fake_open(pages: dict[str | None, dict[str, Any]], calls: list[str | None]):
        def opener(req, timeout=None):
            qs = req.full_url.split("?", 1)[1] if "?" in req.full_url else ""
            after = None
            for part in qs.split("&"):
                if part.startswith("after="):
                    after = part.split("=", 1)[1]
            calls.append(after)
            if after == "expired":
                raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, None)
            return io.BytesIO(json.dumps(pages[after]).encode("utf-8"))

        return opener

    # Strict descending with last_ts (200) < early_cutoff (250) stops after page 1.
    calls: list[str | None] = []
    res_desc = list_sessions_bounded(
        "https://s.invalid",
        "tok",
        max_pages=5,
        early_cutoff_updated_at=250,
        opener=fake_open(pages_desc, calls),
    )
    assert calls == [None]
    assert res_desc.ordering == "descending"
    assert res_desc.has_more is False

    # Equal timestamp (last_ts == 200 == early_cutoff) MUST NOT cut off early.
    calls_eq: list[str | None] = []
    res_eq = list_sessions_bounded(
        "https://s.invalid",
        "tok",
        max_pages=5,
        early_cutoff_updated_at=200,
        opener=fake_open(pages_desc, calls_eq),
    )
    assert calls_eq == [None, "s2"]
    assert len(res_eq.sessions) == 3

    # Ascending order MUST NOT take an early cutoff.
    pages_asc = {
        None: {
            "data": [{"id": "s1", "updated_at": 100}, {"id": "s2", "updated_at": 150}],
            "last_id": "s2",
            "has_more": True,
        },
        "s2": {
            "data": [{"id": "s3", "updated_at": 300}],
            "last_id": "s3",
            "has_more": False,
        },
    }
    calls_asc: list[str | None] = []
    res_asc = list_sessions_bounded(
        "https://s.invalid",
        "tok",
        max_pages=5,
        early_cutoff_updated_at=250,
        opener=fake_open(pages_asc, calls_asc),
    )
    assert calls_asc == [None, "s2"]
    assert res_asc.ordering == "ascending"

    # Expired continuation cursor returns expired_continuation=True.
    res_exp = list_sessions_bounded(
        "https://s.invalid",
        "tok",
        start_after="expired",
        opener=fake_open(pages_desc, []),
    )
    assert res_exp.expired_continuation is True


def test_incremental_server_capture_handles_pagination_midscan_item_expired_cursor_and_auth_recovery(
    tmp_path: Path,
) -> None:
    import urllib.error
    from dataclasses import replace

    from wikibricks.capture import (
        CAPTURE_STATE_OMNIGENT_SERVER,
        LEASE_CAPTURE_OMNIGENT_SERVER,
        capture_omnigent_server_tick,
    )
    from wikibricks.omnigent_server import ListSessionsPageResult

    db = tmp_path / "capture.db"
    store = SQLiteStore(db)
    store.migrate()
    secret_token = "SUPER_SECRET_TOKEN_999"
    secret_url = "https://private-og.example.invalid"

    base_cfg = replace(
        load_config(home=tmp_path, environ={"WIKIBRICKS_DATABASE_PATH": str(db)}),
        capture_omnigent_server_enabled=True,
        capture_omnigent_server=secret_url,
        capture_omnigent_server_profile="test-prof",
        capture_omnigent_server_user_id="dev",
        capture_interval_seconds=300,
        capture_max_exports_per_tick=2,
        capture_max_list_pages_per_tick=1,
    )

    # Disabled source issues zero requests.
    disabled_calls = 0

    def fail_if_called(*args, **kwargs):
        nonlocal disabled_calls
        disabled_calls += 1
        raise AssertionError("disabled source must issue zero requests")

    disabled_res = capture_omnigent_server_tick(
        store,
        replace(base_cfg, capture_omnigent_server_enabled=False),
        now=1000.0,
        list_bounded_fn=fail_if_called,
        export_fn=fail_if_called,
        token_fn=fail_if_called,
    )
    assert disabled_res == {"status": "disabled"}
    assert disabled_calls == 0

    # Multi-tick scan with new item arriving on page 1 mid-scan + equal-timestamp overlap.
    page1_items = [{"id": "s1", "updated_at": 1000}, {"id": "s2", "updated_at": 1100}]
    page2_items = [{"id": "s3", "updated_at": 1200}]

    def fake_list(server, token, *, start_after=None, max_pages=1, **kwargs):
        if start_after is None:
            return ListSessionsPageResult(
                sessions=list(page1_items),
                pages_fetched=1,
                has_more=True,
                next_after="p2",
                truncated=True,
                ordering="ascending",
            )
        if start_after == "p2":
            return ListSessionsPageResult(
                sessions=list(page2_items),
                pages_fetched=1,
                has_more=False,
                next_after=None,
                truncated=False,
                ordering="unknown",
            )
        return ListSessionsPageResult(
            sessions=[],
            pages_fetched=0,
            has_more=False,
            next_after=None,
            truncated=False,
            ordering="unknown",
            expired_continuation=True,
        )

    exported_ids: list[str] = []

    def fake_export(server, session_id, **kwargs):
        exported_ids.append(session_id)
        ts = next(
            item["updated_at"]
            for item in (page1_items + page2_items)
            if item["id"] == session_id
        )
        return _lines(session_id, ts, user_text=f"work on {session_id}")

    # Tick 1: fetches page 1, exports s1 and s2, leaves scan active (committed cursor NOT promoted yet!)
    t1 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=2000.0,
        list_bounded_fn=fake_list,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t1["status"] == "in_progress"
    assert t1["imported"] == 2
    assert store.get_sync_cursor(f"omnigent-server:{secret_url}") == {}

    # Mid-scan: new item s_mid arrives on page 1 with timestamp 1050 (< 1200)!
    page1_items.append({"id": "s_mid", "updated_at": 1050})

    # Tick 2: fetches page 2 (s3), exports s3, needs head verify on next tick (max_pages=1 used up)
    t2 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=2005.0,
        list_bounded_fn=fake_list,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t2["status"] == "in_progress"
    assert t2["imported"] == 1

    # Tick 3: head check discovers s_mid without re-exporting s1/s2, promotes committed cursor to (1200, s3)!
    t3 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=2010.0,
        list_bounded_fn=fake_list,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t3["status"] == "ok"
    assert t3["imported"] == 1
    assert exported_ids == ["s1", "s2", "s3", "s_mid"]
    assert store.get_sync_cursor(f"omnigent-server:{secret_url}") == {
        "updated_at": 1200,
        "id": "s3",
    }

    # Equal-timestamp overlap: session "0-same-sec" arrives at updated_at == 1200 (< "s3" lexicographically!).
    page2_items.append({"id": "0-same-sec", "updated_at": 1200})

    def single_page_all(server, token, **kwargs):
        return ListSessionsPageResult(
            sessions=list(page1_items + page2_items),
            pages_fetched=1,
            has_more=False,
            next_after=None,
            truncated=False,
            ordering="unknown",
        )

    t4 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=2400.0,
        list_bounded_fn=single_page_all,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t4["status"] == "ok"
    assert t4["imported"] == 1
    assert "0-same-sec" in exported_ids

    # Repeated delivery of identical list does zero redundant exports.
    t5 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=2800.0,
        list_bounded_fn=single_page_all,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t5["status"] == "ok"
    assert t5["imported"] == 0

    # Auth failure records sanitized auth_required category, never leaks token/URL, backs off, and recovers.
    def auth_fail(server, token, **kwargs):
        raise urllib.error.HTTPError(f"{secret_url}/v1/sessions?token={secret_token}", 401, "Unauthorized", {}, None)

    t6 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=3200.0,
        list_bounded_fn=auth_fail,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t6["status"] == "error"
    assert t6["error_category"] == "auth_required"
    assert t6["action_required"] is True
    state_json = json.dumps(store.get_sync_cursor(CAPTURE_STATE_OMNIGENT_SERVER))
    assert secret_token not in state_json
    assert secret_url not in state_json
    assert store.get_sync_cursor(CAPTURE_STATE_OMNIGENT_SERVER)["last_success_at"] == 2800.0

    # Backoff prevents retry storm at now=3500 (< 3200 + 1800).
    t7 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=3500.0,
        list_bounded_fn=fail_if_called,
        export_fn=fail_if_called,
        token_fn=fail_if_called,
    )
    assert t7 == {"status": "not_due"}

    # After backoff expires (now=5100), recovery clears error state and preserves progress.
    t8 = capture_omnigent_server_tick(
        store,
        base_cfg,
        now=5100.0,
        list_bounded_fn=single_page_all,
        export_fn=fake_export,
        token_fn=lambda profile, **kw: secret_token,
    )
    assert t8["status"] == "ok"
    recovered = store.get_sync_cursor(CAPTURE_STATE_OMNIGENT_SERVER)
    assert recovered["consecutive_failures"] == 0
    assert recovered["last_error_category"] is None

    # Concurrent worker contention: holding the source lease causes second worker to return busy.
    assert store.acquire_lease(LEASE_CAPTURE_OMNIGENT_SERVER, "worker-1", 300, now=6000.0)
    try:
        busy = capture_omnigent_server_tick(
            store,
            base_cfg,
            now=6000.0,
            force=True,
            list_bounded_fn=fail_if_called,
            export_fn=fail_if_called,
            token_fn=fail_if_called,
        )
        assert busy == {"status": "busy"}
    finally:
        assert store.release_lease(LEASE_CAPTURE_OMNIGENT_SERVER, "worker-1")


def test_incremental_server_capture_expired_continuation_and_partial_export_failure(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from wikibricks.capture import CAPTURE_STATE_OMNIGENT_SERVER, capture_omnigent_server_tick
    from wikibricks.omnigent_server import ListSessionsPageResult

    db = tmp_path / "recover.db"
    store = SQLiteStore(db)
    store.migrate()
    cfg = replace(
        load_config(home=tmp_path, environ={"WIKIBRICKS_DATABASE_PATH": str(db)}),
        capture_omnigent_server_enabled=True,
        capture_omnigent_server="https://og.example.invalid",
        capture_omnigent_server_profile="prof",
        capture_omnigent_server_user_id="dev",
        capture_max_exports_per_tick=5,
        capture_max_list_pages_per_tick=1,
    )

    # Seed an expired continuation cursor on an unfinished scan.
    store.set_sync_cursor(
        CAPTURE_STATE_OMNIGENT_SERVER,
        {
            "status": "in_progress",
            "scan": {
                "active": True,
                "next_after": "expired-token",
                "has_more": True,
                "pending": [],
                "exported_versions": {},
            },
        },
    )
    items = [{"id": "a", "updated_at": 100}, {"id": "b", "updated_at": 200}]
    list_calls: list[str | None] = []

    def list_with_expiry(server, token, *, start_after=None, **kwargs):
        list_calls.append(start_after)
        if start_after == "expired-token":
            return ListSessionsPageResult(
                sessions=[],
                pages_fetched=0,
                has_more=False,
                next_after=None,
                truncated=False,
                ordering="unknown",
                expired_continuation=True,
            )
        return ListSessionsPageResult(
            sessions=list(items),
            pages_fetched=1,
            has_more=False,
            next_after=None,
            truncated=False,
            ordering="ascending",
        )

    fail_b = True

    def flaky_export(server, session_id, **kwargs):
        if session_id == "b" and fail_b:
            raise RuntimeError("export interrupted")
        ts = 100 if session_id == "a" else 200
        return _lines(session_id, ts, user_text=f"session {session_id}")

    first = capture_omnigent_server_tick(
        store,
        cfg,
        now=1000.0,
        list_bounded_fn=list_with_expiry,
        export_fn=flaky_export,
        token_fn=lambda p, **kw: "tok",
    )
    # Expired cursor reset to head (None), exported "a", failed on "b", cursor did NOT advance past "a"!
    assert list_calls == ["expired-token", None]
    assert first["status"] == "error"
    assert first["imported"] == 1
    assert store.get_sync_cursor("omnigent-server:https://og.example.invalid") == {
        "updated_at": 100,
        "id": "a",
    }

    # On recovery after backoff, "b" finishes and cursor advances cleanly to (200, "b").
    fail_b = False
    second = capture_omnigent_server_tick(
        store,
        cfg,
        now=1400.0,
        list_bounded_fn=list_with_expiry,
        export_fn=flaky_export,
        token_fn=lambda p, **kw: "tok",
    )
    assert second["status"] == "ok"
    assert second["imported"] == 1
    assert store.get_sync_cursor("omnigent-server:https://og.example.invalid") == {
        "updated_at": 200,
        "id": "b",
    }



