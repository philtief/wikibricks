"""Ask Databricks how the weekly job is doing.

This reads the Jobs API only. It opens no database connection, so looking at the status never wakes the archive.
"""

from __future__ import annotations

from typing import Any

from wikibricks.config import WikiBricksConfig

_RUNS = 5
_RESULTS = {"SUCCESS": "finished", "TIMEDOUT": "timed out", "CANCELED": "cancelled"}
_WAITING = {"PENDING", "QUEUED", "BLOCKED", "WAITING_FOR_RETRY"}


def job_url(config: WikiBricksConfig) -> str | None:
    """Return the job's address as setup saved it, without asking Databricks."""
    if config.sync_workspace_url and config.sync_job_id:
        return f"{config.sync_workspace_url}/jobs/{config.sync_job_id}"
    return None


def _run(run: Any) -> dict[str, Any]:
    phase = run.state.life_cycle_state.value if run.state and run.state.life_cycle_state else ""
    result = run.state.result_state.value if run.state and run.state.result_state else ""
    if result:
        state = _RESULTS.get(result, "failed")
    elif phase in _WAITING:
        state = "queued"
    elif phase in ("RUNNING", "TERMINATING"):
        state = "running"
    else:
        state = "skipped" if phase == "SKIPPED" else "failed"
    return {"state": state, "started_ms": run.start_time, "ended_ms": run.end_time or None, "url": run.run_page_url}


def _problem(error: Exception, config: WikiBricksConfig) -> str:
    from databricks.sdk.errors import NotFound, PermissionDenied, Unauthenticated

    profile = config.sync_profile
    if isinstance(error, NotFound):
        return f"This workspace has no weekly job of yours. Run: wikibricks setup lakebase --profile {profile}"
    if isinstance(error, PermissionDenied):
        return f"The login of profile {profile} may not see the job."
    # The SDK raises ValueError when a profile is missing or its login cannot be renewed.
    if isinstance(error, (Unauthenticated, ValueError)):
        return f"Databricks needs a new login. Run: databricks auth login --profile {profile}"
    return "Databricks did not answer. Check your connection and reload."


def remote_job_status(config: WikiBricksConfig, *, workspace: Any = None) -> dict[str, Any]:
    """Return the job's link, schedule and latest runs, or the problem that hides them."""
    status: dict[str, Any] = {"url": job_url(config), "schedule": None, "runs": [], "problem": None}
    try:
        from databricks.sdk import WorkspaceClient
        from databricks.sdk.config import Config
        from databricks.sdk.errors import NotFound

        from wikibricks.remote.setup import find_job
    except ImportError:
        return {**status, "problem": "Install wikibricks[lakebase] to see the job here."}
    try:
        if workspace is None:
            workspace = WorkspaceClient(
                config=Config(profile=config.sync_profile, http_timeout_seconds=10, retry_timeout_seconds=10)
            )
        # Setups from before 0.21 did not save the job, so look it up by name.
        job = workspace.jobs.get(config.sync_job_id) if config.sync_job_id else find_job(workspace)
        if job is None:
            raise NotFound("no weekly job")
        status["url"] = f"{workspace.config.host}/jobs/{job.job_id}"
        schedule = job.settings.schedule
        if schedule:
            paused = schedule.pause_status is not None and schedule.pause_status.value == "PAUSED"
            status["schedule"] = "paused" if paused else schedule.quartz_cron_expression
            status["timezone"] = schedule.timezone_id
        for run in workspace.jobs.list_runs(job_id=job.job_id, limit=_RUNS):
            status["runs"].append(_run(run))
            if len(status["runs"]) == _RUNS:
                break
    except Exception as error:  # noqa: BLE001 - the page shows every failure as a sentence
        status["problem"] = _problem(error, config)
    return status


__all__ = ["job_url", "remote_job_status"]
