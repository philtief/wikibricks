from __future__ import annotations

import plistlib
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from wikibricks import daily
from wikibricks.config import WikiBricksConfig, load_config
from wikibricks.storage.sqlite_store import SQLiteStore

MONDAY = datetime(2026, 12, 28, 9, 0).timestamp()


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WikiBricksConfig:
    monkeypatch.setattr(daily, "_asleep", lambda: False)
    monkeypatch.setattr(daily, "_notify", lambda name: None)
    store = SQLiteStore(tmp_path / "wikibricks.db")
    store.migrate()
    store.write_page("topics/a", "A", {"summary": "s", "body": "b"})
    return replace(load_config(home=tmp_path, environ={}), database_path=store.database_path)


def test_daily_runs_once_a_day_and_an_extra_command_cannot_stop_it(
    tmp_path: Path, config: WikiBricksConfig, capsys: pytest.CaptureFixture[str]
):
    marker = tmp_path / "after"
    config = replace(config, daily_before=("exit 3",), daily_after=(f"touch '{marker}'",))

    assert daily.run_daily(config, now=MONDAY) == 1
    assert "FAILED exit 3" in capsys.readouterr().err
    assert (tmp_path / "backups" / "wikibricks-1.db.gz").stat().st_size > 0
    assert marker.exists()

    marker.unlink()
    assert daily.run_daily(config, now=MONDAY + 3600) == 0
    assert not marker.exists()
    assert daily.run_daily(replace(config, daily_before=()), now=MONDAY + 86400) == 0
    assert marker.exists()


def test_daily_stops_and_retries_when_the_store_is_unhealthy(
    tmp_path: Path, config: WikiBricksConfig, monkeypatch: pytest.MonkeyPatch
):
    marker = tmp_path / "after"
    config = replace(config, daily_after=(f"touch '{marker}'",))
    monkeypatch.setattr("wikibricks.maintenance.check_database", lambda _target: {"ok": False})
    assert daily.run_daily(config, now=MONDAY) == 1
    assert not marker.exists()

    monkeypatch.undo()
    monkeypatch.setattr(daily, "_asleep", lambda: False)
    assert daily.run_daily(config, now=MONDAY + 3600) == 0
    assert marker.exists()


def test_daily_syncs_only_when_the_config_names_an_archive(
    config: WikiBricksConfig, monkeypatch: pytest.MonkeyPatch
):
    calls = []
    monkeypatch.setattr("wikibricks.automation.run_remote_cycle", lambda *_args: calls.append(1))
    assert daily.run_daily(config, now=MONDAY) == 0
    assert calls == []

    synced = replace(config, sync_profile="p", sync_project="wikibricks")
    assert daily.run_daily(synced, now=MONDAY, force=True) == 0
    assert calls == [1]
    cursor = SQLiteStore(config.database_path).get_sync_cursor("automation:lakebase-sync")
    assert cursor["last_status"] == "ok"


def test_daily_leaves_the_archive_to_a_background_sync_that_is_running(
    config: WikiBricksConfig, monkeypatch: pytest.MonkeyPatch
):
    calls = []
    monkeypatch.setattr("wikibricks.automation.run_remote_cycle", lambda *_args: calls.append(1))
    store = SQLiteStore(config.database_path)
    assert store.acquire_lease("wikibricks:automation:lakebase-sync", "mcp-server", 600)

    synced = replace(config, sync_profile="p", sync_project="wikibricks")
    assert daily.run_daily(synced, now=MONDAY) == 0
    assert calls == []


def test_daily_reports_a_capture_that_returns_an_error(
    config: WikiBricksConfig, capsys: pytest.CaptureFixture[str]
):
    # Enabled without a user or a database: the tick records the error and returns.
    broken = replace(config, capture_local_enabled=True, capture_local_user_id=None)
    assert daily.run_daily(broken, now=MONDAY) == 1
    assert "FAILED capture local" in capsys.readouterr().err


def test_daily_says_when_another_process_is_capturing(
    config: WikiBricksConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr("wikibricks.capture.capture_local_tick", lambda *_args, **_kw: {"status": "busy"})
    assert daily.run_daily(replace(config, capture_local_enabled=True), now=MONDAY) == 0
    assert "skip: capture is busy" in capsys.readouterr().err


def test_install_daily_registers_the_job_and_keeps_a_handwritten_one(tmp_path: Path):
    plist = tmp_path / "Library" / "LaunchAgents" / "dev.wikibricks.daily.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"ProgramArguments": ["/custom/wikibricks-daily"]}))
    commands = []

    def install() -> dict:
        return daily.install_daily(
            home=tmp_path,
            command="/bin/wikibricks",
            platform="darwin",
            run=lambda argv, **_kwargs: commands.append(argv[1]),
        )

    result = install()
    job = plistlib.loads(plist.read_bytes())
    backup = Path(result["replaced_job"])

    assert job["ProgramArguments"][-2:] == ["/bin/wikibricks", "daily"]
    assert commands == ["bootout", "bootstrap"]
    assert plistlib.loads(backup.read_bytes())["ProgramArguments"] == ["/custom/wikibricks-daily"]
    assert install()["replaced_job"] is None
    assert plistlib.loads(backup.read_bytes())["ProgramArguments"] == ["/custom/wikibricks-daily"]


def test_install_daily_prints_a_crontab_line_elsewhere(tmp_path: Path):
    result = daily.install_daily(home=tmp_path, command="/bin/wikibricks", platform="linux")
    assert result["crontab"] == "0 * * * * /bin/wikibricks daily"
    assert list(tmp_path.iterdir()) == []
