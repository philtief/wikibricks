from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from wikibricks.cli import import_jsonl, import_omnigent
from wikibricks.storage.sqlite_store import SQLiteStore


def _omnigent_db(path: Path) -> str:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE conversations (id BLOB, created_at INT, updated_at INT, "
        "title TEXT, archived INT, agent_id BLOB, workspace_id INT)"
    )
    connection.execute("CREATE TABLE agents (id BLOB, name TEXT, workspace_id INT)")
    connection.execute(
        "CREATE TABLE conversation_items (conversation_id BLOB, workspace_id INT, "
        "position INT, type INT, data TEXT)"
    )
    conversation_id = bytes.fromhex("aa" * 16)
    agent_id = bytes.fromhex("bb" * 16)
    connection.execute(
        "INSERT INTO agents VALUES (?, ?, ?)", (agent_id, "codex-native-ui", 0)
    )
    connection.execute(
        "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, 1788084000, 1788087600, "Design local memory", 0, agent_id, 0),
    )
    rows = [
        (1, {"role": "user", "content": [{"text": "Use PostgreSQL locally"}]}),
        (2, {"name": "shell", "arguments": {"cmd": "psql --version"}, "call_id": "c1"}),
        (3, {"output": "psql 16\x00ready", "call_id": "c1"}),
        (1, {"role": "assistant", "content": "Done"}),
    ]
    for position, (item_type, data) in enumerate(rows):
        connection.execute(
            "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?)",
            (conversation_id, 0, position, item_type, json.dumps(data)),
        )
    connection.commit()
    connection.close()
    return "aa" * 16


def test_omnigent_import_is_read_only_resumable_and_keeps_codex_metadata(
    tmp_path: Path,
):
    chat_db = tmp_path / "chat.db"
    conversation_id = _omnigent_db(chat_db)

    first = import_omnigent(
        database_url=tmp_path / "local.db",
        db_path=chat_db,
        user_id="u",
    )
    second = import_omnigent(
        database_url=tmp_path / "local.db",
        db_path=chat_db,
        user_id="u",
    )

    store = SQLiteStore(tmp_path / "local.db")
    page = store.read_page(f"omnigent-sessions/u/2026/08/30/{conversation_id}")
    assert first == {"scanned": 1, "imported": 1, "skipped": 0, "errors": 0}
    assert second == {"scanned": 0, "imported": 0, "skipped": 0, "errors": 0}
    with store.connection() as conn:
        assert conn.execute("SELECT agent FROM sessions").fetchone()[0] == "codex-native-ui"
    assert [event["kind"] for event in page["events"]] == [
        "user",
        "tool_call",
        "tool_result",
        "assistant",
    ]
    assert page["events"][2]["content"] == "psql 16\ufffdready"
    with sqlite3.connect(chat_db) as connection:
        assert connection.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1


def test_jsonl_import_reports_bad_records_without_aborting_batch(
    tmp_path: Path,
):
    source = tmp_path / "sessions.jsonl"
    source.write_text(
        "not-json\n"
        + json.dumps(
            {
                "schema_version": 1,
                "session": {
                    "harness": "other",
                    "external_id": "ok",
                    "user_id": "u",
                    "events": [{"external_id": "0", "kind": "user", "content": "hello"}],
                },
            }
        )
        + "\n"
    )

    result = import_jsonl(database_url=tmp_path / "local.db", source=source)

    assert result == {"scanned": 2, "imported": 1, "errors": 1}
    assert SQLiteStore(tmp_path / "local.db").read_page("other-sessions/u/1970/01/01/ok") is not None


def test_local_capture_tick_handles_equal_timestamp_overlap_and_shared_lease(tmp_path: Path):
    from dataclasses import replace

    from wikibricks.capture import (
        CAPTURE_STATE_LOCAL,
        LEASE_CAPTURE_LOCAL,
        capture_local_tick,
    )
    from wikibricks.config import load_config

    chat_db = tmp_path / "chat.db"
    first_id = _omnigent_db(chat_db)  # id = "aa"*16, updated_at = 1788087600
    target_db = tmp_path / "memory.db"
    store = SQLiteStore(target_db)
    store.migrate()

    cfg = replace(
        load_config(home=tmp_path, environ={"WIKIBRICKS_DATABASE_PATH": str(target_db)}),
        capture_local_enabled=True,
        capture_local_db_path=chat_db,
        capture_local_user_id="dev",
        capture_interval_seconds=300,
        capture_max_exports_per_tick=10,
    )

    first = capture_local_tick(store, cfg, now=1000.0)
    assert first["status"] == "ok"
    assert first["imported"] == 1

    # Insert a new conversation with the EXACT SAME updated_at but lexicographically smaller ID ("00"*16 < "aa"*16)!
    smaller_id = bytes.fromhex("00" * 16)
    with sqlite3.connect(chat_db) as conn:
        agent_id = bytes.fromhex("bb" * 16)
        conn.execute(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?)",
            (smaller_id, 1788084000, 1788087600, "Same second session", 0, agent_id, 0),
        )
        conn.execute(
            "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?)",
            (smaller_id, 0, 0, 1, json.dumps({"role": "user", "content": "same second note"})),
        )
        conn.commit()

    second = capture_local_tick(store, cfg, now=1400.0)
    assert second["status"] == "ok"
    assert second["imported"] == 1
    assert store.read_page(f"omnigent-sessions/dev/2026/08/30/{first_id}") is not None
    assert store.read_page(f"omnigent-sessions/dev/2026/08/30/{'00' * 16}") is not None

    # Repeated delivery imports nothing new.
    third = capture_local_tick(store, cfg, now=1800.0)
    assert third["status"] == "ok"
    assert third["imported"] == 0

    # Shared lease prevents concurrent worker overlap.
    assert store.acquire_lease(LEASE_CAPTURE_LOCAL, "mcp-worker-1", 300, now=2200.0)
    try:
        busy = capture_local_tick(store, cfg, now=2200.0)
        assert busy == {"status": "busy"}
    finally:
        assert store.release_lease(LEASE_CAPTURE_LOCAL, "mcp-worker-1")

    state = store.get_sync_cursor(CAPTURE_STATE_LOCAL)
    assert state["last_success_at"] == 1800.0
    assert state["last_session_updated_at"] == 1788087600
    assert str(chat_db) not in json.dumps(state)
