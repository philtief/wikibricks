"""Zero-touch local capture, maintenance, and optional archive synchronization."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator
from uuid import UUID

from wikibricks.capture import (
    SCHEDULER_STATE_KEY,
    capture_local_tick,
    capture_omnigent_server_tick,
    classify_capture_error,
    compute_backoff_seconds,
    source_lease,
)
from wikibricks.config import WikiBricksConfig, load_config
from wikibricks.storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from wikibricks.postgres_store import PostgresStore

_LOGGER = logging.getLogger(__name__)
_LOCK_NAME = "wikibricks:background-automation"
_REMOTE_LOCK_NAME = "wikibricks:automation:lakebase-sync"
_LOCAL_CURSOR = "automation:local-maintenance"
_REMOTE_CURSOR = "automation:lakebase-sync"


def _due(store: Any, target: str, interval_hours: int, now: float) -> bool:
    cursor = store.get_sync_cursor(target)
    next_retry = cursor.get("next_retry_at")
    if next_retry is not None:
        return now >= float(next_retry)
    latest = max(
        float(cursor.get("attempted_at", 0)),
        float(cursor.get("completed_at", 0)),
    )
    return now - latest >= interval_hours * 3600


def _mark_attempt(store: Any, target: str, now: float) -> None:
    prev = dict(store.get_sync_cursor(target))
    prev["attempted_at"] = now
    store.set_sync_cursor(target, prev)


def _mark_complete(store: Any, target: str, now: float) -> None:
    prev = dict(store.get_sync_cursor(target))
    prev.update(
        {
            "attempted_at": now,
            "completed_at": now,
            "last_success_at": now,
            "last_status": "ok",
            "consecutive_failures": 0,
            "next_retry_at": None,
            "last_error_category": None,
            "remedy": None,
            "action_required": False,
        }
    )
    store.set_sync_cursor(target, prev)


def _mark_failure(
    store: Any,
    target: str,
    now: float,
    exc: BaseException,
    *,
    max_backoff_seconds: int,
) -> dict[str, Any]:
    prev = dict(store.get_sync_cursor(target))
    failures = int(prev.get("consecutive_failures") or 0) + 1
    category, remedy, action_required = classify_capture_error(exc)
    backoff = compute_backoff_seconds(
        failures,
        base_interval=300,
        category=category,
        cap_seconds=max_backoff_seconds,
    )
    updated = {
        **prev,
        "attempted_at": now,
        "last_status": "error",
        "consecutive_failures": failures,
        "next_retry_at": now + backoff,
        "last_error_category": category,
        "remedy": remedy,
        "action_required": action_required,
    }
    store.set_sync_cursor(target, updated)
    return updated


@contextmanager
def record_remote_sync(
    store: Any,
    *,
    max_backoff_seconds: int,
    now: float | None = None,
) -> Iterator[None]:
    """Record the outcome of one archive sync so that doctor can report it."""
    current_time = time.time() if now is None else now
    _mark_attempt(store, _REMOTE_CURSOR, current_time)
    try:
        yield
    except Exception as exc:
        _mark_failure(
            store,
            _REMOTE_CURSOR,
            current_time,
            exc,
            max_backoff_seconds=max_backoff_seconds,
        )
        raise
    _mark_complete(store, _REMOTE_CURSOR, current_time)


@contextmanager
def _single_runner(store: Any, *, now: float | None = None) -> Iterator[bool]:
    if isinstance(store, SQLiteStore):
        owner = f"{os.getpid()}:{threading.get_ident()}"
        acquired = store.acquire_lease(_LOCK_NAME, owner, 600, now=now)
        try:
            yield acquired
        finally:
            if acquired:
                store.release_lease(_LOCK_NAME, owner)
        return
    with store.connection() as conn:
        acquired = bool(
            conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))",
                (_LOCK_NAME,),
            ).fetchone()[0]
        )
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))",
                    (_LOCK_NAME,),
                )


def _pending_run_ids(store: PostgresStore) -> list[Any]:
    with store.connection() as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT run_id FROM curation_runs "
                "WHERE received_at IS NOT NULL AND applied_at IS NULL "
                "ORDER BY input_watermark, published_at, run_id"
            ).fetchall()
        ]


def run_remote_cycle(
    local: PostgresStore | SQLiteStore,
    config: WikiBricksConfig,
    *,
    remote_url_factory: Callable[[Any], str] | None = None,
) -> dict[str, Any]:
    """Push, pull, and safely apply remote work without a user command."""
    if not config.sync_profile or not config.sync_project:
        return {"status": "disabled"}

    from wikibricks.remote.lakebase import (
        LakebaseTarget,
        pull_curation_patches,
        sync_to_archive,
    )

    target = LakebaseTarget(
        project=config.sync_project,
        branch=config.sync_branch,
        endpoint=config.sync_endpoint,
        database=config.sync_database,
        profile=config.sync_profile,
    )
    database_url = (
        remote_url_factory(target)
        if remote_url_factory is not None
        else target.fresh_database_url()
    )
    archive = sync_to_archive(
        local,
        database_url,
        limit=config.sync_batch_size,
        drain=True,
    )
    database_url = (
        remote_url_factory(target)
        if remote_url_factory is not None
        else target.fresh_database_url()
    )
    pulled = pull_curation_patches(local, database_url)
    return {
        "status": "complete",
        "archive": archive,
        "pulled": pulled,
        **apply_pending_runs(local, policy=config.sync_apply_policy),
    }


def apply_pending_runs(local: PostgresStore | SQLiteStore, *, policy: str) -> dict[str, Any]:
    """Apply downloaded runs; a conflicting group keeps the local page."""
    from wikibricks.curation import apply_run, resolve_conflict

    applications = []
    kept_local_runs: set[str] = set()
    for run_id in _pending_run_ids(local):
        result = apply_run(local, run_id, policy=policy)
        applications.append(result)
        for group in result["groups"]:
            if group["status"] != "conflict":
                continue
            resolve_conflict(
                local,
                run_id,
                group_id=UUID(group["group_id"]),
                action="keep_local",
            )
            kept_local_runs.add(str(run_id))
    return {
        "applications": applications,
        "kept_local_runs": sorted(kept_local_runs),
    }


def run_background_cycle(
    config: WikiBricksConfig | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Run due work once. Each subsystem and capture source fails and locks independently."""
    active = config or load_config()
    if not active.automation_enabled:
        return {"status": "disabled"}
    current_time = time.time() if now is None else now
    database_target: str | Any = active.database_url or active.database_path
    store: Any = SQLiteStore(active.database_path)
    if active.database_url:
        from wikibricks.postgres_store import PostgresStore

        store = PostgresStore(active.database_url)
    store.migrate()

    # Record scheduler tick visibility without promising continuous execution when no client is active.
    store.set_sync_cursor(
        SCHEDULER_STATE_KEY,
        {
            "last_tick_at": current_time,
            "poll_seconds": active.automation_poll_seconds,
            "capture_interval_seconds": active.capture_interval_seconds,
        },
    )

    result: dict[str, Any] = {"status": "complete"}
    capture_ran = False

    # Independent per-source capture runs off its own lease so a slow remote sync never blocks local capture.
    if active.capture_local_enabled:
        capture_ran = True
        try:
            result["capture_local"] = capture_local_tick(store, active, now=current_time)
        except Exception as exc:
            category, _, _ = classify_capture_error(exc)
            _LOGGER.warning("WikiBricks local capture failed (%s)", category)
            result["capture_local_error"] = category

    if active.capture_omnigent_server_enabled:
        capture_ran = True
        try:
            result["capture_omnigent_server"] = capture_omnigent_server_tick(
                store, active, now=current_time
            )
        except Exception as exc:
            category, _, _ = classify_capture_error(exc)
            _LOGGER.warning("WikiBricks omnigent-server capture failed (%s)", category)
            result["capture_omnigent_server_error"] = category

    # Independent archive sync retry under its own lease so it never blocks local capture or reruns local maintenance.
    if (
        active.sync_profile
        and active.sync_project
        and _due(store, _REMOTE_CURSOR, active.sync_interval_hours, current_time)
    ):
        with source_lease(store, _REMOTE_LOCK_NAME, ttl_seconds=600, now=current_time) as remote_ok:
            if remote_ok:
                try:
                    with record_remote_sync(
                        store,
                        max_backoff_seconds=active.sync_interval_hours * 3600,
                        now=current_time,
                    ):
                        result["remote"] = run_remote_cycle(store, active)
                except Exception as exc:
                    _LOGGER.warning("WikiBricks remote sync failed: %s", exc)
                    result["remote_error"] = str(exc)
            else:
                result["remote_status"] = "busy"

    with _single_runner(store, now=current_time) as acquired:
        if not acquired:
            if not capture_ran and "remote" not in result and "remote_error" not in result:
                return {"status": "busy"}
            result["maintenance_status"] = "busy"
            return result

        if _due(
            store,
            _LOCAL_CURSOR,
            active.automation_local_maintenance_hours,
            current_time,
        ):
            try:
                from wikibricks.maintenance import curate_database

                _mark_attempt(store, _LOCAL_CURSOR, current_time)
                result["maintenance"] = curate_database(database_target)
                _mark_complete(store, _LOCAL_CURSOR, current_time)
            except Exception as exc:
                _LOGGER.warning("WikiBricks local maintenance failed: %s", exc)
                _mark_failure(
                    store,
                    _LOCAL_CURSOR,
                    current_time,
                    exc,
                    max_backoff_seconds=active.automation_local_maintenance_hours * 3600,
                )
                result["maintenance_error"] = str(exc)
    return result


async def run_background_loop() -> None:
    """Run automation beside an MCP server without delaying tool calls."""
    while True:
        delay = 300
        try:
            config = load_config()
            delay = config.automation_poll_seconds
            if config.capture_local_enabled or config.capture_omnigent_server_enabled:
                delay = min(delay, config.capture_interval_seconds)
            if config.automation_enabled:
                await asyncio.to_thread(run_background_cycle, config)
        except Exception as exc:
            _LOGGER.warning("WikiBricks background cycle failed: %s", exc)
        await asyncio.sleep(delay)


__all__ = [
    "run_background_cycle",
    "run_background_loop",
    "run_remote_cycle",
]
