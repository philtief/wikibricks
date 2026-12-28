"""The daily job: backup, capture, curation, archive sync, and a weekly vacuum."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from wikibricks.config import WikiBricksConfig

LABEL = "dev.wikibricks.daily"
_VACUUM_SECONDS = 7 * 86400


def _asleep() -> bool:
    """A missed trigger can fire in a dark wake, when the network is unreliable."""
    if sys.platform != "darwin":
        return False
    state = subprocess.run(["/usr/bin/pmset", "-g", "systemstate"], capture_output=True, text=True)
    return state.returncode == 0 and "Graphics" not in state.stdout


def _notify(name: str) -> None:
    if sys.platform == "darwin":
        text = "A step failed. See ~/.wikibricks/logs/daily.stderr.log"
        subprocess.run(
            ["/usr/bin/osascript", "-e", f'display notification "{text}" with title "WikiBricks daily"'],
            capture_output=True,
        )


def _log(message: str) -> None:
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}", file=sys.stderr, flush=True)


def _step(name: str, action: Callable[[], Any]) -> bool:
    _log(f"start {name}")
    try:
        action()
    except Exception as exc:
        _log(f"FAILED {name}: {exc}")
        _notify(name)
        return False
    _log(f"done {name}")
    return True


def run_daily(config: WikiBricksConfig, *, now: float | None = None, force: bool = False) -> int:
    """Run the day's work once; the scheduler may call this every hour."""
    from wikibricks.automation import REMOTE_LOCK_NAME, record_remote_sync, run_remote_cycle
    from wikibricks.capture import capture_local_tick, capture_omnigent_server_tick, source_lease
    from wikibricks.maintenance import backup_database, check_database, curate_database, vacuum_database
    from wikibricks.storage.sqlite_store import SQLiteStore

    current = time.time() if now is None else now
    today = datetime.fromtimestamp(current).date()
    store = SQLiteStore(config.database_url or config.database_path)
    target = store.database_path
    done = target.parent / "logs" / "daily.last-success"
    vacuumed = target.parent / "logs" / "daily.last-vacuum"
    if not force:
        if done.exists() and datetime.fromtimestamp(done.stat().st_mtime).date() >= today:
            _log("skip: already succeeded today")
            return 0
        if _asleep():
            _log("skip: the machine is asleep (dark wake)")
            return 0
    done.parent.mkdir(parents=True, exist_ok=True)

    def check() -> None:
        report = check_database(target)
        if not report["ok"]:
            raise RuntimeError(f"unhealthy store: {report}")

    def capture(tick: Callable[..., dict[str, Any]]) -> None:
        result = tick(store, config, now=current)
        if result["status"] == "error":
            raise RuntimeError(f"{result['error_category']}; see wikibricks doctor")
        if result["status"] in ("busy", "not_due"):
            _log(f"skip: capture is {result['status']}")

    def sync() -> None:
        with source_lease(store, REMOTE_LOCK_NAME, ttl_seconds=600) as acquired:
            if not acquired:
                _log("skip: an MCP server is syncing right now")
                return
            with record_remote_sync(store, max_backoff_seconds=config.sync_interval_hours * 3600):
                run_remote_cycle(store, config)

    def shell(command: str) -> Callable[[], Any]:
        return lambda: subprocess.run(command, shell=True, check=True)

    def stamp(path: Path) -> None:
        path.touch()
        os.utime(path, (current, current))

    # A failing local step ends the run, and the next trigger retries it.
    backup = target.parent / "backups" / f"wikibricks-{today.isoweekday()}.db.gz"
    if not _step("backup", lambda: backup_database(target, backup)):
        return 1
    # Capture, extra commands, and the archive can fail without stopping the rest.
    ok = True
    if config.capture_local_enabled:
        ok &= _step("capture local", lambda: capture(capture_local_tick))
    if config.capture_omnigent_server_enabled:
        ok &= _step("capture omnigent-server", lambda: capture(capture_omnigent_server_tick))
    for command in config.daily_before:
        ok &= _step(command, shell(command))
    if not (_step("curate", lambda: curate_database(target)) and _step("check", check)):
        return 1
    for command in config.daily_after:
        ok &= _step(command, shell(command))
    if config.sync_profile and config.sync_project:
        ok &= _step("sync lakebase", sync)
    if not vacuumed.exists() or current - vacuumed.stat().st_mtime >= _VACUUM_SECONDS:
        if not _step("vacuum", lambda: vacuum_database(target)):
            return 1
        stamp(vacuumed)
    stamp(done)
    return 0 if ok else 1


def install_daily(
    *,
    home: Path | None = None,
    command: str | None = None,
    platform: str = sys.platform,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Register `wikibricks daily` with launchd, or return the crontab line to add."""
    home = home or Path.home()
    command = command or shutil.which("wikibricks") or sys.argv[0]
    if platform != "darwin":
        return {"status": "manual", "crontab": f"0 * * * * {command} daily"}
    logs = home / ".wikibricks" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    # caffeinate keeps the Mac from idle-sleeping in the middle of a run.
    arguments = ["/usr/bin/caffeinate", "-i", "-s", command, "daily"]
    path = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    replaced = None
    if path.exists() and plistlib.loads(path.read_bytes()).get("ProgramArguments") != arguments:
        replaced = path.with_suffix(".plist.bak")
        shutil.copy2(path, replaced)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        plistlib.dumps(
            {
                "Label": LABEL,
                "ProgramArguments": arguments,
                # launchd starts jobs with a minimal PATH; extra commands need the user's.
                "EnvironmentVariables": {"PATH": os.environ.get("PATH", os.defpath)},
                "StartInterval": 3600,
                "StandardOutPath": str(logs / "daily.stdout.log"),
                "StandardErrorPath": str(logs / "daily.stderr.log"),
            }
        )
    )
    domain = f"gui/{os.getuid()}"
    run(["/bin/launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True, capture_output=True)
    return {
        "status": "installed",
        "job": str(path),
        "replaced_job": str(replaced) if replaced else None,
    }


__all__ = ["install_daily", "run_daily"]
