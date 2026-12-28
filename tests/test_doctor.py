"""Tests for read-only, offline wikibricks doctor diagnostics (R05)."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from wikibricks import cli as cli_module
from wikibricks.automation import run_background_cycle
from wikibricks.capture import CAPTURE_STATE_LOCAL, CAPTURE_STATE_OMNIGENT_SERVER
from wikibricks.client import WikiClient
from wikibricks.config import load_config
from wikibricks.doctor import build_doctor_report, render_doctor_text
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.storage.sqlite_store import SQLiteStore


def test_doctor_missing_database_does_not_create_or_mutate_files(tmp_path: Path):
    missing_db = tmp_path / "does-not-exist" / "wikibricks.db"
    home = tmp_path / "home"
    home.mkdir()

    report = build_doctor_report(
        missing_db,
        config=load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(missing_db)}),
        home=home,
        which=lambda _: None,
    )

    assert report["schema_version"] == 1
    assert report["database"]["status"] == "error"
    assert report["database"]["exists"] is False
    assert report["database"]["reason"] == "database_missing"
    assert report["database"]["remedy"]
    assert report["usable_local"] is False
    assert report["exit_code"] == 1
    # Must NOT create the missing database or parent directory!
    assert not missing_db.exists()
    assert not missing_db.parent.exists()


def test_doctor_busy_store_reports_error_without_blocking_or_mutating(tmp_path: Path):
    db = tmp_path / "busy.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "home"
    home.mkdir()

    # Switch to DELETE journal mode and take an EXCLUSIVE lock to simulate an unavailable/busy store.
    locker = sqlite3.connect(db, isolation_level=None)
    locker.execute("PRAGMA journal_mode=DELETE")
    locker.execute("BEGIN EXCLUSIVE")
    try:
        report = build_doctor_report(
            db,
            config=load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)}),
            home=home,
            which=lambda _: None,
        )
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert report["database"]["status"] == "error"
    assert report["database"]["reason"] == "database_busy"
    assert report["exit_code"] == 1
    assert report["usable_local"] is False


def test_doctor_distinguishes_configured_unobserved_observed_and_malformed_clients(
    tmp_path: Path,
):
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "home"

    # Present-but-unobserved Cursor config
    cursor_cfg = home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps({"mcpServers": {"wikibricks": {"command": "/tools/wikibricks-mcp"}}}),
        encoding="utf-8",
    )

    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})
    unobserved = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)
    assert unobserved["exit_code"] == 0
    assert unobserved["usable_local"] is True
    assert unobserved["clients"]["clients"]["cursor"]["configured"] is True
    assert unobserved["clients"]["clients"]["cursor"]["status"] == "unknown"
    assert "does not prove non-use" in unobserved["clients"]["clients"]["cursor"]["note"]
    assert unobserved["observed_activity"]["status"] == "unknown"
    assert unobserved["optional_tools"]["graphviz_dot"]["status"] == "warning"
    assert unobserved["optional_tools"]["omnigent_cli"]["status"] == "warning"

    # Now record real tool activity and sessions (distinguishing cursor vs cursor-native)
    client = WikiClient(db)
    client.write_page("topics/alpha", "Alpha", {"summary": "S", "body": "Body"})
    client.search("Alpha")
    client.read_page("topics/alpha")
    store.ingest_session(
        SessionRecord(
            harness="cursor",
            external_id="cur-1",
            user_id="dev",
            events=[SessionEvent(external_id="1", kind="user", content="standalone cursor")],
        )
    )
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="og-1",
            user_id="dev",
            events=[SessionEvent(external_id="1", kind="user", content="omnigent cursor")],
            metadata={"omnigent_harness": "cursor-native"},
        )
    )

    observed = build_doctor_report(db, config=cfg, home=home, which=lambda name: f"/bin/{name}")
    assert observed["exit_code"] == 0
    assert observed["clients"]["clients"]["cursor"]["status"] == "ok"
    assert observed["observed_activity"]["status"] == "ok"
    assert observed["observed_activity"]["total_tool_events"] >= 2
    assert observed["observed_activity"]["sessions_by_runtime"]["cursor"]["session_count"] == 1
    assert observed["observed_activity"]["sessions_by_runtime"]["cursor-native"]["session_count"] == 1

    # Now corrupt Cursor config JSON -> actionable failure (exit 1), untouched file
    cursor_cfg.write_text("{broken json\n", encoding="utf-8")
    broken = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)
    assert broken["clients"]["clients"]["cursor"]["status"] == "error"
    assert broken["clients"]["status"] == "error"
    assert broken["exit_code"] == 1
    assert cursor_cfg.read_text(encoding="utf-8") == "{broken json\n"


def test_doctor_keeps_failed_remote_sync_visible_after_local_success_and_redacts_sentinels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    db = tmp_path / "sentinels.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "secret-user-home-sentinel"
    home.mkdir()

    token_sentinel = "TOKEN_SENTINEL_XYZ_987"
    profile_sentinel = "PROFILE_SENTINEL_SECRET"
    url_sentinel = "https://server-sentinel.internal.invalid"
    prompt_sentinel = "SECRET_PROMPT_QUERY_DO_NOT_PRINT"

    # Log an operation containing a sensitive query to ensure doctor never echoes queries.
    client = WikiClient(db)
    client.search(prompt_sentinel)

    config = replace(
        load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)}),
        sync_profile=profile_sentinel,
        sync_project="proj-secret-sentinel",
        capture_local_enabled=True,
        capture_local_db_path=tmp_path / "chat.db",
        capture_local_user_id="dev",
        capture_omnigent_server_enabled=True,
        capture_omnigent_server=url_sentinel,
        capture_omnigent_server_profile=profile_sentinel,
        capture_omnigent_server_user_id="dev",
    )

    # Simulate failed remote archive sync + succeeded local maintenance in one cycle.
    def fail_remote(*_args, **_kwargs):
        raise RuntimeError(f"auth failed with {token_sentinel} at {url_sentinel}")

    monkeypatch.setattr("wikibricks.automation.run_remote_cycle", fail_remote)
    # Seed local capture success (with distinct last poll vs last session update)
    store.set_sync_cursor(
        CAPTURE_STATE_LOCAL,
        {
            "status": "ok",
            "last_attempt_at": 1_800_000_500.0,
            "last_success_at": 1_800_000_500.0,
            "last_session_updated_at": 1_800_000_100,
            "consecutive_failures": 0,
            "backlog_pending": 0,
        },
    )
    store.set_sync_cursor(
        CAPTURE_STATE_OMNIGENT_SERVER,
        {
            "status": "ok",
            "last_attempt_at": 1_800_000_600.0,
            "last_success_at": 1_800_000_600.0,
            "last_session_updated_at": 1_800_000_200,
            "consecutive_failures": 0,
            "backlog_pending": 0,
        },
    )

    run_background_cycle(
        replace(config, capture_local_enabled=False, capture_omnigent_server_enabled=False),
        now=1_800_000_700.0,
    )

    # Snapshot DB bytes/mtime before running doctor to verify strictly read-only behavior.
    mtime_before = db.stat().st_mtime_ns
    report = build_doctor_report(db, config=config, home=home, which=lambda _: None, now=1_800_000_710.0)
    mtime_after = db.stat().st_mtime_ns
    assert mtime_before == mtime_after

    # Failed remote sync stays visible even though local maintenance & local capture succeeded!
    assert report["sync"]["status"] == "error"
    assert report["sync"]["local_maintenance"]["status"] == "ok"
    assert report["capture"]["sources"]["local"]["status"] == "ok"
    assert (
        report["capture"]["sources"]["local"]["last_success_at"]
        != report["capture"]["sources"]["local"]["last_session_updated_at"]
    )
    assert report["exit_code"] == 1

    serialized = json.dumps(report) + "\n" + render_doctor_text(report)
    for sentinel in (
        token_sentinel,
        profile_sentinel,
        url_sentinel,
        prompt_sentinel,
        str(home),
        str(db),
        "proj-secret-sentinel",
    ):
        assert sentinel not in serialized


def test_cli_doctor_exit_codes_and_check_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    db = tmp_path / "cli.db"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    # 1. Missing DB -> exit 1, still does not create DB
    rc_missing = cli_module.main(["--database-path", str(db), "doctor", "--json"])
    assert rc_missing == 1
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["schema_version"] == 1
    assert missing_payload["database"]["status"] == "error"
    assert not db.exists()

    # 2. Clean initialized DB -> exit 0 in both text and JSON modes
    SQLiteStore(db).migrate()
    rc_ok = cli_module.main(["--database-path", str(db), "doctor"])
    assert rc_ok == 0
    text_out = capsys.readouterr().out
    assert "WikiBricks Doctor" in text_out
    assert "[database] ok" in text_out

    # 3. Invalid CLI arguments -> exit 2
    with pytest.raises(SystemExit) as exc:
        cli_module.main(["--database-path", str(db), "doctor", "--not-a-flag"])
    assert exc.value.code == 2
    capsys.readouterr()

    # 4. Legacy wikibricks check remains unchanged and compatible
    rc_check = cli_module.main(["--database-path", str(db), "check"])
    assert rc_check == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["ok"] is True
    assert "integrity" in check_payload


def _capture_sql(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every SQL statement executed on sqlite connections opened from now on."""
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    return statements


def _integrity_statements(statements: list[str]) -> list[str]:
    return [s for s in statements if "quick_check" in s.lower() or "integrity_check" in s.lower()]


def test_doctor_integrity_false_skips_check_and_reports_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "memory.db"
    SQLiteStore(db).migrate()
    home = tmp_path / "home"
    home.mkdir()
    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})

    statements = _capture_sql(monkeypatch)
    report = build_doctor_report(db, config=cfg, home=home, which=lambda _: None, integrity=False)

    assert statements, "doctor should still have queried the database"
    assert _integrity_statements(statements) == []
    assert report["database"]["integrity"] == "not_checked"
    assert report["database"]["status"] == "ok"
    assert report["usable_local"] is True
    assert report["overall_status"] != "error"
    assert report["exit_code"] == 0


def test_doctor_checks_integrity_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "memory.db"
    SQLiteStore(db).migrate()
    home = tmp_path / "home"
    home.mkdir()
    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})

    statements = _capture_sql(monkeypatch)
    report = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)

    assert _integrity_statements(statements)
    assert report["database"]["integrity"] == "ok"


def test_cli_doctor_still_runs_integrity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    db = tmp_path / "memory.db"
    SQLiteStore(db).migrate()
    monkeypatch.setenv("HOME", str(tmp_path))

    statements = _capture_sql(monkeypatch)
    code = cli_module.main(["--database-path", str(db), "doctor", "--json"])

    assert code in (0, 1)
    assert _integrity_statements(statements)
    assert json.loads(capsys.readouterr().out)["database"]["integrity"] == "ok"


def _ingest_runtime_session(store: SQLiteStore, external_id: str, *, harness: str, runtime: str | None):
    store.ingest_session(
        SessionRecord(
            harness=harness,
            external_id=external_id,
            user_id="dev",
            events=[SessionEvent(external_id="1", kind="user", content="Acme planning")],
            metadata={"omnigent_harness": runtime} if runtime else {},
        )
    )


def test_doctor_client_observed_sessions_map_runtimes_and_note_matches_count(tmp_path: Path):
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    wb_entry = json.dumps({"mcpServers": {"wikibricks": {"command": "/tools/wikibricks-mcp"}}})
    (home / ".cursor" / "mcp.json").write_text(wb_entry, encoding="utf-8")
    (home / ".claude.json").write_text(wb_entry, encoding="utf-8")
    (home / ".kimi").mkdir()
    (home / ".kimi" / "mcp.json").write_text(wb_entry, encoding="utf-8")

    for i, runtime in enumerate(["claude-native", "claude-native", "claude-sdk", "claude-native-ui"]):
        _ingest_runtime_session(store, f"c{i}", harness="omnigent", runtime=runtime)
    _ingest_runtime_session(store, "cur-a", harness="omnigent", runtime="cursor-native")
    _ingest_runtime_session(store, "cur-b", harness="cursor", runtime=None)
    _ingest_runtime_session(store, "x1", harness="omnigent", runtime="codex-native")

    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})
    clients = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)["clients"]["clients"]

    assert clients["claude"]["observed_sessions"] == 4
    assert clients["claude"]["note"] == "Configured; 4 sessions observed."
    assert clients["cursor"]["observed_sessions"] == 2
    assert clients["cursor"]["note"] == "Configured; 2 sessions observed."
    # kimi has no matching runtime: count is 0 and the note says so instead of claiming activity.
    assert clients["kimi"]["observed_sessions"] == 0
    assert clients["kimi"]["note"].startswith("Configured; no sessions observed yet")
    assert "activity has been observed" not in clients["kimi"]["note"]


def test_doctor_client_note_singular_and_zero_with_global_tool_events(tmp_path: Path):
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"wikibricks": {"command": "/tools/wikibricks-mcp"}}}),
        encoding="utf-8",
    )
    WikiClient(db).search("Acme")  # tool events exist, but no client sessions
    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})

    zero = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)["clients"]["clients"]["claude"]
    assert zero["observed_sessions"] == 0
    assert zero["note"].startswith("Configured; no sessions observed yet")

    _ingest_runtime_session(store, "c1", harness="omnigent", runtime="claude-native")
    one = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)["clients"]["clients"]["claude"]
    assert one["observed_sessions"] == 1
    assert one["note"] == "Configured; 1 session observed."


def test_doctor_manifest_client_note_matches_count(tmp_path: Path):
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    home = tmp_path / "home"
    (home / ".wikibricks").mkdir(parents=True)
    (home / ".wikibricks" / "omnigent-install.json").write_text(
        json.dumps({"harnesses": {"codex": "configured", "pi": "configured"}}),
        encoding="utf-8",
    )
    WikiClient(db).search("Acme")  # tool events exist, so the old note claimed activity
    _ingest_runtime_session(store, "x1", harness="omnigent", runtime="codex-native")
    _ingest_runtime_session(store, "x2", harness="omnigent", runtime="codex-native")
    cfg = load_config(home=home, environ={"WIKIBRICKS_DATABASE_PATH": str(db)})

    clients = build_doctor_report(db, config=cfg, home=home, which=lambda _: None)["clients"]["clients"]

    assert clients["codex"]["observed_sessions"] == 2
    assert clients["codex"]["note"] == "Configured via install manifest; 2 sessions observed."
    assert clients["pi"]["observed_sessions"] == 0
    assert clients["pi"]["note"].startswith("Configured via install manifest; no sessions observed yet")
    assert "activity observed" not in clients["pi"]["note"]


def test_doctor_reports_an_overdue_weekly_remote_job(tmp_path: Path):
    store = SQLiteStore(tmp_path / "wiki.db")
    store.migrate()
    config = replace(load_config(), database_path=store.database_path, sync_profile="p", sync_project="w")
    now = time.time()
    store.set_sync_cursor("automation:lakebase-sync", {"last_success_at": now, "last_status": "ok"})

    def report(days_ago: int, pending: int) -> dict:
        last = datetime.fromtimestamp(now - days_ago * 86400, timezone.utc).isoformat()
        store.set_sync_cursor("remote:maintenance", {"last_batch_at": last, "pending_messages": pending})
        return build_doctor_report(store.database_path, config=config)

    assert report(2, 40)["sync"]["status"] == "ok"
    assert report(20, 0)["sync"]["status"] == "ok"  # nothing to read, so no batch is fine
    overdue = report(20, 40)
    assert overdue["sync"]["status"] == "warning"
    assert "last finished a batch" in overdue["sync"]["remedy"]
    assert "remote_job_unread_messages=40" in render_doctor_text(overdue)
