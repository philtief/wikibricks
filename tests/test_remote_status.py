from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from databricks.sdk.errors import NotFound, Unauthenticated
from databricks.sdk.service.jobs import BaseRun, CronSchedule, PauseStatus, RunLifeCycleState, RunResultState, RunState

from wikibricks import browse
from wikibricks.config import load_config
from wikibricks.remote.status import remote_job_status
from wikibricks.storage.sqlite_store import SQLiteStore

STARTED = 1798461304007


def _config(tmp_path: Path, sync: str = "  profile: p\n  job_id: 7\n  workspace_url: https://example.test\n"):
    path = tmp_path / ".wikibricks" / "config.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"sync:\n{sync}")
    return load_config(home=tmp_path, environ={})


def _run(phase: RunLifeCycleState, result: RunResultState | None = None) -> BaseRun:
    return BaseRun(
        start_time=STARTED,
        end_time=STARTED + 4_260_000 if result else 0,
        run_page_url="https://example.test/run/1",
        state=RunState(life_cycle_state=phase, result_state=result),
    )


def _workspace(runs=(), *, error: Exception | None = None, name: str = "WikiBricks weekly remote maintenance"):
    schedule = CronSchedule("0 0 4 ? * SUN", "UTC", PauseStatus.UNPAUSED)
    job = SimpleNamespace(
        job_id=7, creator_user_name="me@example.test", settings=SimpleNamespace(name=name, schedule=schedule)
    )

    def get(job_id):
        if error:
            raise error
        assert job_id == 7
        return job

    return SimpleNamespace(
        config=SimpleNamespace(host="https://example.test"),
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(user_name="me@example.test")),
        jobs=SimpleNamespace(
            get=get, list=lambda name: [job] if name == job.settings.name else [], list_runs=lambda **_: iter(runs)
        ),
    )


def test_status_reads_the_job_that_setup_saved(tmp_path: Path):
    runs = [
        _run(RunLifeCycleState.RUNNING),
        _run(RunLifeCycleState.TERMINATED, RunResultState.SUCCESS),
        _run(RunLifeCycleState.INTERNAL_ERROR, RunResultState.TIMEDOUT),
        _run(RunLifeCycleState.TERMINATED, RunResultState.FAILED),
        _run(RunLifeCycleState.QUEUED),
        _run(RunLifeCycleState.TERMINATED, RunResultState.SUCCESS),
    ]

    status = remote_job_status(_config(tmp_path), workspace=_workspace(runs))

    assert status["url"] == "https://example.test/jobs/7" and status["problem"] is None
    assert [run["state"] for run in status["runs"]] == ["running", "finished", "timed out", "failed", "queued"]


def test_status_finds_the_job_of_an_older_setup_by_name(tmp_path: Path):
    config = _config(tmp_path, "  profile: p\n")
    found = remote_job_status(config, workspace=_workspace(name="[personal] WikiBricks weekly remote maintenance"))
    assert found["url"] == "https://example.test/jobs/7"
    missing = remote_job_status(config, workspace=_workspace(name="someone else's job"))
    assert "wikibricks setup lakebase --profile p" in missing["problem"]


@pytest.mark.parametrize(
    ("error", "advice"),
    [
        (NotFound("gone"), "wikibricks setup lakebase --profile p"),
        (Unauthenticated("expired"), "databricks auth login --profile p"),
        (ValueError("no such profile"), "databricks auth login --profile p"),
        (ConnectionError("offline"), "Check your connection"),
    ],
)
def test_status_turns_failures_into_advice_and_keeps_the_link(tmp_path: Path, error, advice):
    status = remote_job_status(_config(tmp_path), workspace=_workspace(error=error))
    assert advice in status["problem"] and str(error) not in status["problem"]
    assert status["url"] == "https://example.test/jobs/7"


def test_status_without_the_lakebase_extra_says_what_to_install(tmp_path: Path, monkeypatch):
    monkeypatch.setitem(sys.modules, "databricks.sdk", None)
    assert "wikibricks[lakebase]" in remote_job_status(_config(tmp_path))["problem"]


def test_pages_load_without_asking_databricks(tmp_path: Path, monkeypatch):
    config = _config(tmp_path)
    monkeypatch.setattr("wikibricks.doctor.load_config", lambda **_: config)
    monkeypatch.setattr(browse, "remote_job_status", lambda config: pytest.fail("a page waited for Databricks"))
    store = SQLiteStore(tmp_path / "wiki.db")
    store.migrate()

    today, health = (browse.route(store.database_path, path, {})[1] for path in ("/today", "/health"))
    assert 'data-remote="/remote?line=1"' in today and 'data-remote="/remote"' in health
    assert "/static/remote.js" in today and "/static/remote.js" in health
    assert "/static/remote.js" not in browse.route(store.database_path, "/projects", {})[1]
    assert "The next sync counts the messages" in health

    store.set_sync_cursor(
        "remote:maintenance", {"pending_messages": 14179, "counted_at": "2026-12-28T12:35:03+00:00"}
    )
    assert "14,179 messages were waiting" in browse.route(store.database_path, "/health", {})[1]


def test_pages_offer_setup_when_there_is_no_remote(tmp_path: Path, monkeypatch):
    config = load_config(home=tmp_path, environ={})
    monkeypatch.setattr("wikibricks.doctor.load_config", lambda **_: config)
    store = SQLiteStore(tmp_path / "wiki.db")
    store.migrate()

    assert "Remote curation" not in browse.route(store.database_path, "/today", {})[1]
    health = browse.route(store.database_path, "/health", {})[1]
    assert "wikibricks setup lakebase --profile PROFILE" in health and "data-remote=" not in health


def test_fragment_describes_the_schedule_and_runs(tmp_path: Path, monkeypatch):
    config = _config(tmp_path)
    workspace = _workspace([_run(RunLifeCycleState.TERMINATED, RunResultState.FAILED)])
    monkeypatch.setattr(browse, "load_config", lambda: config)
    monkeypatch.setattr(browse, "remote_job_status", lambda config: remote_job_status(config, workspace=workspace))

    fragment = browse.route(tmp_path / "missing.db", "/remote", {})[1]
    assert "It runs every Sunday at 04:00 UTC." in fragment
    assert '<span class="chip err">failed</span>' in fragment and "1 h 11 min" in fragment
    line = browse.route(tmp_path / "missing.db", "/remote", {"line": ["1"]})[1]
    assert "Last run failed" in line and 'href="/health#remote"' in line
