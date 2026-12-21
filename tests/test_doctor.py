"""Tests for read-only, offline wikibricks doctor diagnostics (R05)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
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
