"""Bounded, lease-protected incremental and manual session capture."""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from wikibricks.adapters.omnigent import (
    conversation_to_session,
    is_syncable_conversation,
    load_conversations,
)
from wikibricks.adapters.omnigent_export import export_to_session
from wikibricks.config import WikiBricksConfig
from wikibricks.omnigent_server import (
    export_session as default_export_session,
)
from wikibricks.omnigent_server import (
    list_project_names as default_list_project_names,
)
from wikibricks.omnigent_server import (
    list_sessions as default_list_sessions,
)
from wikibricks.omnigent_server import (
    list_sessions_bounded as default_list_sessions_bounded,
)
from wikibricks.omnigent_server import (
    resolve_token as default_resolve_token,
)
from wikibricks.projects import sync_omnigent_project_names
from wikibricks.storage.sqlite_store import SQLiteStore

_LOGGER = logging.getLogger(__name__)

LEASE_CAPTURE_LOCAL = "wikibricks:capture:local"
LEASE_CAPTURE_OMNIGENT_SERVER = "wikibricks:capture:omnigent-server"

CAPTURE_STATE_LOCAL = "capture-state:local"
CAPTURE_STATE_OMNIGENT_SERVER = "capture-state:omnigent-server"
SCHEDULER_STATE_KEY = "capture-state:scheduler"

_MAX_BACKOFF_SECONDS = 3600
_AUTH_BACKOFF_SECONDS = 1800
_MAX_SEEN_IDS = 500


def classify_capture_error(exc: BaseException) -> tuple[str, str, bool]:
    """Return a sanitized (category, remedy, action_required) tuple without secrets or paths."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return (
                "auth_required",
                "Authentication expired or denied. Re-authenticate with your configured profile before retrying.",
                True,
            )
        if exc.code == 429:
            return (
                "rate_limited",
                "Remote server rate limit reached. Capture will back off and retry automatically.",
                False,
            )
        if exc.code in (400, 404, 410):
            return (
                "invalid_request",
                "Remote server rejected the request or cursor. Check configured server settings.",
                True,
            )
        if 500 <= exc.code <= 599:
            return (
                "server_error",
                "Remote server returned a temporary error. Capture will back off and retry.",
                False,
            )
        return (
            "http_error",
            "Remote server returned an unexpected HTTP status. Capture will retry after backoff.",
            False,
        )
    if isinstance(exc, (TimeoutError, socket.timeout, subprocess.TimeoutExpired)):
        return (
            "timeout",
            "Capture timed out waiting for the source. Capture will retry after backoff.",
            False,
        )
    if isinstance(exc, (urllib.error.URLError, ConnectionError)):
        return (
            "network_unavailable",
            "Remote endpoint is unreachable. Local memory remains usable offline.",
            False,
        )
    if isinstance(exc, FileNotFoundError):
        return (
            "source_missing",
            "Configured local session database does not exist yet.",
            True,
        )
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return (
                "source_busy",
                "Source database is busy. Capture will retry on the next tick.",
                False,
            )
        return (
            "source_unreadable",
            "Local session database could not be read. Verify file permissions and schema.",
            True,
        )
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = str(getattr(exc, "stderr", "") or "").lower()
        if any(token in stderr for token in ("401", "403", "unauth", "token", "login", "expired")):
            return (
                "auth_required",
                "CLI authentication failed. Re-authenticate with your configured profile.",
                True,
            )
        return (
            "export_failed",
            "Session export command failed. Verify Omnigent CLI authentication and retry.",
            False,
        )
    if isinstance(exc, ValueError):
        msg = str(exc).lower()
        if "token" in msg or "auth" in msg:
            return (
                "auth_required",
                "Authentication token could not be resolved. Re-authenticate with your configured profile.",
                True,
            )
        return (
            "config_invalid",
            "Capture configuration is invalid or incomplete. Check ~/.wikibricks/config.yml.",
            True,
        )
    msg = str(exc).lower()
    if any(token in msg for token in ("401", "403", "unauth", "token", "auth")):
        return (
            "auth_required",
            "Authentication failed. Re-authenticate with your configured profile.",
            True,
        )
    return (
        "capture_failed",
        "Capture step failed. Local memory remains intact; retry after checking source health.",
        False,
    )


def compute_backoff_seconds(
    consecutive_failures: int,
    *,
    base_interval: int = 300,
    category: str = "capture_failed",
    cap_seconds: int = _MAX_BACKOFF_SECONDS,
) -> int:
    """Compute capped exponential backoff to prevent retry storms."""
    if category in {"auth_required", "config_invalid"}:
        return min(max(base_interval, _AUTH_BACKOFF_SECONDS), cap_seconds)
    exponent = max(0, min(consecutive_failures - 1, 6))
    return min(base_interval * (2**exponent), cap_seconds)


@contextmanager
def source_lease(
    store: Any,
    lease_name: str,
    *,
    ttl_seconds: int = 300,
    now: float | None = None,
) -> Iterator[bool]:
    """Acquire a shared per-source lease without holding an open DB transaction."""
    if isinstance(store, SQLiteStore):
        owner = f"{os.getpid()}:{threading.get_ident()}"
        acquired = store.acquire_lease(lease_name, owner, ttl_seconds, now=now)
        try:
            yield acquired
        finally:
            if acquired:
                store.release_lease(lease_name, owner)
        return

    with store.connection() as conn:
        acquired = bool(
            conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))",
                (lease_name,),
            ).fetchone()[0]
        )
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))",
                    (lease_name,),
                )


def _source_updated_at(session: dict[str, Any]) -> int:
    try:
        return int(session.get("updated_at") or 0)
    except (TypeError, ValueError):
        return 0


def _session_key(session: dict[str, Any]) -> tuple[int, str]:
    return (_source_updated_at(session), str(session.get("id") or ""))


def _record_failure_state(
    store: Any,
    state_key: str,
    *,
    now: float,
    exc: BaseException,
    base_interval: int,
    scan: dict[str, Any] | None = None,
    backlog_pending: int = 0,
) -> dict[str, Any]:
    prev = dict(store.get_sync_cursor(state_key))
    failures = int(prev.get("consecutive_failures") or 0) + 1
    category, remedy, action_required = classify_capture_error(exc)
    backoff = compute_backoff_seconds(failures, base_interval=base_interval, category=category)
    updated = {
        "status": "error",
        "last_attempt_at": now,
        "last_success_at": prev.get("last_success_at"),
        "last_session_updated_at": prev.get("last_session_updated_at"),
        "last_imported_count": int(prev.get("last_imported_count") or 0),
        "consecutive_failures": failures,
        "next_retry_at": now + backoff,
        "last_error_category": category,
        "remedy": remedy,
        "action_required": action_required,
        "backlog_pending": backlog_pending,
        "seen_at_watermark": list(prev.get("seen_at_watermark") or [])[:_MAX_SEEN_IDS],
    }
    if scan is not None:
        updated["scan"] = scan
    elif "scan" in prev:
        updated["scan"] = prev["scan"]
    store.set_sync_cursor(state_key, updated)
    return updated


def _record_success_state(
    store: Any,
    state_key: str,
    *,
    now: float,
    imported: int,
    last_session_updated_at: int | None,
    seen_at_watermark: list[str] | None = None,
    scan: dict[str, Any] | None = None,
    backlog_pending: int = 0,
    in_progress: bool = False,
) -> dict[str, Any]:
    prev = dict(store.get_sync_cursor(state_key))
    prev_session_ts = prev.get("last_session_updated_at")
    effective_session_ts = last_session_updated_at
    if prev_session_ts is not None and (
        effective_session_ts is None or int(prev_session_ts) > int(effective_session_ts)
    ):
        effective_session_ts = int(prev_session_ts)
    updated: dict[str, Any] = {
        "status": "in_progress" if in_progress else "ok",
        "last_attempt_at": now,
        "last_success_at": now,
        "last_session_updated_at": effective_session_ts,
        "last_imported_count": imported,
        "consecutive_failures": 0,
        "next_retry_at": None,
        "last_error_category": None,
        "remedy": None,
        "action_required": False,
        "backlog_pending": backlog_pending,
        "seen_at_watermark": (
            list(seen_at_watermark)[:_MAX_SEEN_IDS]
            if seen_at_watermark is not None
            else list(prev.get("seen_at_watermark") or [])[:_MAX_SEEN_IDS]
        ),
    }
    if scan is not None:
        updated["scan"] = scan
    store.set_sync_cursor(state_key, updated)
    return updated


def import_local_omnigent_db(
    store: Any,
    *,
    db_path: Path,
    user_id: str,
    since_days: int = 0,
    limit: int = 0,
    now: float | None = None,
    use_lease: bool = True,
    allow_equal_timestamp_overlap: bool = False,
    record_state: bool = False,
    base_interval: int = 300,
) -> dict[str, Any]:
    """Import conversations from a local Omnigent chat.db read-only, sharing a per-source lease."""
    current_time = time.time() if now is None else now
    if not db_path.exists():
        exc = FileNotFoundError(f"Omnigent store not found: {db_path}")
        if record_state:
            _record_failure_state(
                store,
                CAPTURE_STATE_LOCAL,
                now=current_time,
                exc=exc,
                base_interval=base_interval,
            )
        raise exc

    def _run() -> dict[str, Any]:
        target = f"omnigent:{db_path.resolve()}"
        saved = store.get_sync_cursor(target)
        state = store.get_sync_cursor(CAPTURE_STATE_LOCAL)
        cursor: tuple[int, str] | None = None
        if "updated_at" in saved and "conversation_id" in saved:
            cursor = (int(saved["updated_at"]), str(saved["conversation_id"]))
        seen_at_ts: set[str] = set(state.get("seen_at_watermark") or [])
        since_epoch = int(current_time - since_days * 86400) if since_days else None

        query_cursor = cursor
        query_since = since_epoch
        if allow_equal_timestamp_overlap and cursor is not None:
            # Query from committed updated_at inclusive so same-second edits on earlier IDs are seen.
            query_cursor = None
            query_since = cursor[0] if query_since is None else min(query_since, cursor[0])

        fetch_limit = (limit + len(seen_at_ts) + 1) if (limit and allow_equal_timestamp_overlap) else limit
        conversations = load_conversations(
            db_path,
            cursor=query_cursor,
            since_epoch=query_since,
            limit=fetch_limit,
        )
        if allow_equal_timestamp_overlap and cursor is not None:
            filtered = []
            for conv in conversations:
                conv_ts = int(conv.get("updated_at") or 0)
                conv_id = str(conv["conversation_id"])
                if conv_ts > cursor[0]:
                    filtered.append(conv)
                elif conv_ts == cursor[0] and conv_id not in seen_at_ts and conv_id != cursor[1]:
                    filtered.append(conv)
            conversations = filtered

        has_more_backlog = bool(limit and len(conversations) > limit)
        if limit:
            conversations = conversations[:limit]

        result: dict[str, Any] = {
            "scanned": len(conversations),
            "imported": 0,
            "skipped": 0,
            "errors": 0,
        }
        last_cursor = cursor
        max_ts = cursor[0] if cursor is not None else None
        active_seen = set(seen_at_ts)
        if cursor is not None:
            active_seen.add(cursor[1])

        first_error: BaseException | None = None
        for conversation in conversations:
            try:
                if is_syncable_conversation(conversation):
                    record = conversation_to_session(conversation, user_id=user_id)
                    store.ingest_session(record)
                    result["imported"] += 1
                else:
                    result["skipped"] += 1
                conv_ts = int(conversation.get("updated_at") or 0)
                conv_id = str(conversation["conversation_id"])
                if last_cursor is None or (conv_ts, conv_id) >= last_cursor:
                    if last_cursor is None or conv_ts > last_cursor[0]:
                        active_seen = {conv_id}
                    else:
                        active_seen.add(conv_id)
                    last_cursor = (conv_ts, conv_id)
                elif last_cursor is not None and conv_ts == last_cursor[0]:
                    active_seen.add(conv_id)
                if max_ts is None or conv_ts > max_ts:
                    max_ts = conv_ts
            except Exception as exc:
                result["errors"] += 1
                first_error = exc
                print(
                    f"conversation {conversation.get('conversation_id', '?')}: {exc}",
                    file=sys.stderr,
                )
                break
        if last_cursor is not None:
            store.set_sync_cursor(
                target,
                {"updated_at": last_cursor[0], "conversation_id": last_cursor[1]},
            )
        if record_state:
            if first_error is not None:
                _record_failure_state(
                    store,
                    CAPTURE_STATE_LOCAL,
                    now=current_time,
                    exc=first_error,
                    base_interval=base_interval,
                    backlog_pending=max(1, len(conversations) - result["imported"] - result["skipped"]),
                )
            else:
                _record_success_state(
                    store,
                    CAPTURE_STATE_LOCAL,
                    now=current_time,
                    imported=result["imported"],
                    last_session_updated_at=max_ts,
                    seen_at_watermark=sorted(active_seen),
                    backlog_pending=1 if has_more_backlog else 0,
                    in_progress=has_more_backlog,
                )
        return result

    if not use_lease:
        return _run()
    with source_lease(store, LEASE_CAPTURE_LOCAL, ttl_seconds=300, now=current_time) as acquired:
        if not acquired:
            return {"status": "busy", "scanned": 0, "imported": 0, "skipped": 0, "errors": 0}
        return _run()


def _sync_project_names(
    store: Any,
    server: str,
    token_fn: Callable[[], str],
    lister: Callable[..., dict[str, str]] | None,
    **kwargs: Any,
) -> dict[str, str]:
    """Fetch and store Omnigent project names once; a failure only logs a warning."""
    if lister is None:
        return {}
    try:
        names = lister(server, token_fn(), **kwargs)
        sync_omnigent_project_names(store, server, names)
        return dict(names)
    except Exception as exc:
        category, _, _ = classify_capture_error(exc)
        _LOGGER.warning("WikiBricks Omnigent project names unavailable (%s)", category)
        return {}


def import_omnigent_server_manual(
    store: Any,
    *,
    server: str,
    profile: str,
    user_id: str,
    since_days: int = 0,
    limit: int = 0,
    now: float | None = None,
    list_fn: Callable[..., list[dict[str, Any]]] | None = None,
    export_fn: Callable[..., list[str]] | None = None,
    token_fn: Callable[[str], str] | None = None,
    convert_fn: Callable[..., Any] | None = None,
    project_names_fn: Callable[..., dict[str, str]] | None = None,
) -> dict[str, int]:
    """Manual Omnigent server import keeping existing CLI semantics and shared lease."""
    current_time = time.time() if now is None else now
    lister = list_fn or default_list_sessions
    exporter = export_fn or default_export_session
    resolver = token_fn or default_resolve_token
    converter = convert_fn or export_to_session

    with source_lease(store, LEASE_CAPTURE_OMNIGENT_SERVER, ttl_seconds=600, now=current_time) as acquired:
        if not acquired:
            raise RuntimeError("Omnigent server capture is currently busy in another worker")

        target = f"omnigent-server:{server}"
        saved = store.get_sync_cursor(target)
        token = resolver(profile)
        try:
            listed_sessions = lister(server, token)
        except urllib.error.HTTPError as error:
            if error.code not in (401, 403):
                raise
            token = resolver(profile)
            listed_sessions = lister(server, token)
        project_names = _sync_project_names(store, server, lambda: token, project_names_fn)
        convert_extra = {"project_names": project_names} if project_names else {}
        since_epoch = int(current_time - since_days * 86400) if since_days else None
        cursor = (int(saved.get("updated_at") or 0), str(saved.get("id") or ""))

        selected = [
            session
            for session in listed_sessions
            if _source_updated_at(session) > 0
            and (
                _session_key(session) > cursor
                or (since_epoch is not None and _source_updated_at(session) >= since_epoch)
            )
        ]
        selected.sort(key=_session_key)
        if limit:
            selected = selected[:limit]

        result = {"scanned": len(selected), "imported": 0, "skipped": 0, "errors": 0}
        for session in selected:
            updated_at, session_id = _session_key(session)
            try:
                record = converter(
                    exporter(server, session_id),
                    user_id=user_id,
                    server=server,
                    list_metadata=session,
                    **convert_extra,
                )
                if record is None:
                    result["skipped"] += 1
                else:
                    store.ingest_session(record)
                    result["imported"] += 1
            except Exception as exc:
                result["errors"] += 1
                print(f"session {session_id or '?'}: {exc}", file=sys.stderr)
                break
            if _session_key(session) > cursor:
                cursor = _session_key(session)
                store.set_sync_cursor(target, {"updated_at": updated_at, "id": session_id})
        return result


def _is_source_due(
    state: dict[str, Any],
    *,
    interval_seconds: int,
    now: float,
) -> bool:
    next_retry = state.get("next_retry_at")
    if next_retry is not None:
        return now >= float(next_retry)
    scan = state.get("scan")
    if isinstance(scan, dict) and scan.get("active"):
        # Unfinished bounded scan resumes immediately on the next tick unless backing off.
        return True
    last_success = state.get("last_success_at")
    last_attempt = state.get("last_attempt_at")
    latest = max(float(last_success or 0), float(last_attempt or 0))
    if latest == 0:
        return True
    return now - latest >= interval_seconds


def capture_local_tick(
    store: Any,
    config: WikiBricksConfig,
    *,
    now: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run one bounded incremental local capture tick if explicitly enabled and due."""
    if not config.capture_local_enabled:
        return {"status": "disabled"}
    current_time = time.time() if now is None else now
    state = store.get_sync_cursor(CAPTURE_STATE_LOCAL)
    if not force and not _is_source_due(
        state, interval_seconds=config.capture_interval_seconds, now=current_time
    ):
        return {"status": "not_due"}

    if not config.capture_local_user_id or config.capture_local_db_path is None:
        err = ValueError("local capture requires explicit db_path and user_id")
        recorded = _record_failure_state(
            store,
            CAPTURE_STATE_LOCAL,
            now=current_time,
            exc=err,
            base_interval=config.capture_interval_seconds,
        )
        return {"status": "error", "error_category": recorded["last_error_category"]}

    try:
        outcome = import_local_omnigent_db(
            store,
            db_path=config.capture_local_db_path,
            user_id=config.capture_local_user_id,
            since_days=config.capture_local_since_days,
            limit=config.capture_max_exports_per_tick,
            now=current_time,
            use_lease=True,
            allow_equal_timestamp_overlap=True,
            record_state=True,
            base_interval=config.capture_interval_seconds,
        )
    except Exception as exc:
        category, _, _ = classify_capture_error(exc)
        return {"status": "error", "error_category": category}

    if outcome.get("status") == "busy":
        return {"status": "busy"}
    if outcome.get("errors"):
        latest = store.get_sync_cursor(CAPTURE_STATE_LOCAL)
        return {
            "status": "error",
            "error_category": latest.get("last_error_category", "capture_failed"),
            **outcome,
        }
    latest = store.get_sync_cursor(CAPTURE_STATE_LOCAL)
    return {"status": latest.get("status", "ok"), **outcome}


def capture_omnigent_server_tick(
    store: Any,
    config: WikiBricksConfig,
    *,
    now: float | None = None,
    force: bool = False,
    list_bounded_fn: Callable[..., Any] | None = None,
    export_fn: Callable[..., list[str]] | None = None,
    token_fn: Callable[..., str] | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    list_projects_fn: Callable[..., dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Run one bounded incremental Omnigent server capture tick with saved continuation & backoff."""
    if not config.capture_omnigent_server_enabled:
        return {"status": "disabled"}

    current_time = time.time() if now is None else now
    state = store.get_sync_cursor(CAPTURE_STATE_OMNIGENT_SERVER)
    if not force and not _is_source_due(
        state, interval_seconds=config.capture_interval_seconds, now=current_time
    ):
        return {"status": "not_due"}

    if not (
        config.capture_omnigent_server
        and config.capture_omnigent_server_profile
        and config.capture_omnigent_server_user_id
    ):
        err = ValueError("omnigent_server capture requires explicit server, profile, and user_id")
        recorded = _record_failure_state(
            store,
            CAPTURE_STATE_OMNIGENT_SERVER,
            now=current_time,
            exc=err,
            base_interval=config.capture_interval_seconds,
        )
        return {"status": "error", "error_category": recorded["last_error_category"]}

    server = config.capture_omnigent_server
    profile = config.capture_omnigent_server_profile
    user_id = config.capture_omnigent_server_user_id
    max_exports = config.capture_max_exports_per_tick
    max_pages = config.capture_max_list_pages_per_tick
    max_seconds = config.capture_max_tick_seconds
    req_timeout = config.capture_request_timeout_seconds
    exp_timeout = config.capture_export_timeout_seconds
    base_interval = config.capture_interval_seconds

    lister = list_bounded_fn or default_list_sessions_bounded
    exporter = export_fn or default_export_session
    resolver = token_fn or default_resolve_token
    # Project names come from the real server only; injected listers (tests) opt in explicitly.
    names_lister = list_projects_fn or (default_list_project_names if list_bounded_fn is None else None)

    lease_ttl = max(300, max_seconds * 2)
    with source_lease(store, LEASE_CAPTURE_OMNIGENT_SERVER, ttl_seconds=lease_ttl, now=current_time) as acquired:
        if not acquired:
            return {"status": "busy"}

        deadline = time.monotonic() + max_seconds
        target = f"omnigent-server:{server}"
        saved_cursor = store.get_sync_cursor(target)
        committed_ts = int(saved_cursor.get("updated_at") or 0)
        committed_id = str(saved_cursor.get("id") or "")
        seen_at_watermark: set[str] = set(state.get("seen_at_watermark") or [])
        if committed_id:
            seen_at_watermark.add(committed_id)

        since_epoch = (
            int(current_time - config.capture_omnigent_server_since_days * 86400)
            if config.capture_omnigent_server_since_days
            else None
        )

        # Load any unfinished scan state from prior tick.
        raw_scan = state.get("scan")
        if isinstance(raw_scan, dict) and raw_scan.get("active"):
            scan_next_after: str | None = raw_scan.get("next_after")
            scan_has_more = bool(raw_scan.get("has_more"))
            scan_multi_tick = scan_next_after is not None or bool(raw_scan.get("exported_versions"))
            scan_needs_head_verify = bool(raw_scan.get("needs_head_verify"))
            pending_by_id: dict[str, dict[str, Any]] = {
                str(item["id"]): dict(item)
                for item in (raw_scan.get("pending") or [])
                if isinstance(item, dict) and item.get("id")
            }
            exported_versions: dict[str, int] = {
                str(k): int(v)
                for k, v in (raw_scan.get("exported_versions") or {}).items()
            }
        else:
            scan_next_after = None
            scan_has_more = True
            scan_multi_tick = False
            scan_needs_head_verify = False
            pending_by_id = {}
            exported_versions = {}

        def _resolve_token_safe() -> str:
            try:
                return resolver(profile, timeout_seconds=req_timeout)
            except TypeError:
                return resolver(profile)

        def _list_pages(*, start_after: str | None, pages: int, early_cutoff: int | None):
            token = _resolve_token_safe()
            kwargs: dict[str, Any] = {
                "start_after": start_after,
                "max_pages": pages,
                "timeout_seconds": req_timeout,
                "deadline_monotonic": deadline,
                "early_cutoff_updated_at": early_cutoff,
                "opener": opener,
            }
            try:
                return lister(server, token, **kwargs)
            except urllib.error.HTTPError as error:
                if error.code not in (401, 403):
                    raise
                token = _resolve_token_safe()
                return lister(server, token, **kwargs)

        def _ingest_candidates(items: list[dict[str, Any]]) -> None:
            for item in items:
                sid = str(item.get("id") or "")
                ts = _source_updated_at(item)
                if not sid or ts <= 0:
                    continue
                if exported_versions.get(sid) == ts:
                    continue
                eligible = (
                    ts > committed_ts
                    or (ts == committed_ts and sid not in seen_at_watermark)
                    or (since_epoch is not None and ts >= since_epoch)
                )
                if not eligible:
                    continue
                existing = pending_by_id.get(sid)
                if existing is None or _source_updated_at(existing) < ts:
                    pending_by_id[sid] = dict(item)

        pages_fetched = 0
        try:
            # 1. Bounded listing phase if more pages remain in this scan.
            if scan_has_more:
                early_cutoff = committed_ts if (committed_ts > 0 and since_epoch is None) else None
                page_res = _list_pages(
                    start_after=scan_next_after,
                    pages=max_pages,
                    early_cutoff=early_cutoff,
                )
                if page_res.expired_continuation:
                    # Continuation cursor expired on server: restart fresh scan from head without advancing cursor.
                    scan_next_after = None
                    scan_multi_tick = False
                    scan_needs_head_verify = False
                    page_res = _list_pages(
                        start_after=None,
                        pages=max_pages,
                        early_cutoff=early_cutoff,
                    )
                pages_fetched += page_res.pages_fetched
                _ingest_candidates(page_res.sessions)
                scan_has_more = bool(page_res.has_more)
                scan_next_after = page_res.next_after if scan_has_more else None
                if scan_multi_tick and not scan_has_more:
                    scan_needs_head_verify = True

            # 2. If a multi-tick scan just finished listing, run a bounded head check so any item
            # that arrived mid-scan on page 1 is caught before promoting the committed cursor.
            if not scan_has_more and scan_needs_head_verify and pages_fetched < max_pages:
                if time.monotonic() < deadline:
                    head_res = _list_pages(
                        start_after=None,
                        pages=1,
                        early_cutoff=committed_ts if (committed_ts > 0 and since_epoch is None) else None,
                    )
                    pages_fetched += head_res.pages_fetched
                    _ingest_candidates(head_res.sessions)
                    scan_needs_head_verify = False
        except Exception as exc:
            scan_snapshot = {
                "active": True,
                "next_after": scan_next_after,
                "has_more": scan_has_more,
                "needs_head_verify": scan_needs_head_verify,
                "pending": list(pending_by_id.values()),
                "exported_versions": exported_versions,
            }
            recorded = _record_failure_state(
                store,
                CAPTURE_STATE_OMNIGENT_SERVER,
                now=current_time,
                exc=exc,
                base_interval=base_interval,
                scan=scan_snapshot,
                backlog_pending=len(pending_by_id) + (1 if scan_has_more else 0),
            )
            return {
                "status": "error",
                "error_category": recorded["last_error_category"],
                "remedy": recorded["remedy"],
                "action_required": recorded["action_required"],
                "pages_fetched": pages_fetched,
                "scanned": 0,
                "imported": 0,
                "skipped": 0,
                "errors": 1,
            }

        # Project names: one bounded fetch per run; failures never fail the tick.
        project_names: dict[str, str] = {}
        if names_lister is not None and time.monotonic() < deadline:
            project_names = _sync_project_names(
                store,
                server,
                _resolve_token_safe,
                names_lister,
                timeout_seconds=req_timeout,
                opener=opener,
            )

        # 3. Export phase (bounded by max_exports and deadline).
        ordered_pending = sorted(pending_by_id.values(), key=_session_key)
        imported = 0
        skipped = 0
        errors = 0
        exported_this_tick = 0
        failed_exc: BaseException | None = None
        can_promote_inline = (not scan_has_more) and (not scan_needs_head_verify) and (not scan_multi_tick)

        for session in ordered_pending:
            if exported_this_tick >= max_exports or time.monotonic() >= deadline:
                break
            ts, sid = _session_key(session)
            try:
                try:
                    lines = exporter(server, sid, timeout_seconds=exp_timeout)
                except TypeError:
                    lines = exporter(server, sid)
                record = export_to_session(
                    lines,
                    user_id=user_id,
                    server=server,
                    list_metadata=session,
                    project_names=project_names,
                )
                if record is None:
                    skipped += 1
                else:
                    store.ingest_session(record)
                    imported += 1
            except Exception as exc:
                errors += 1
                failed_exc = exc
                break

            exported_this_tick += 1
            exported_versions[sid] = ts
            pending_by_id.pop(sid, None)

            if can_promote_inline:
                if ts > committed_ts:
                    committed_ts = ts
                    committed_id = sid
                    seen_at_watermark = {sid}
                    store.set_sync_cursor(target, {"updated_at": committed_ts, "id": committed_id})
                elif ts == committed_ts:
                    seen_at_watermark.add(sid)
                    if sid > committed_id:
                        committed_id = sid
                        store.set_sync_cursor(target, {"updated_at": committed_ts, "id": committed_id})

        # 4. If failure occurred, preserve unfinished scan state and NEVER promote past the failure.
        if failed_exc is not None:
            scan_snapshot = {
                "active": True,
                "next_after": scan_next_after,
                "has_more": scan_has_more,
                "needs_head_verify": scan_needs_head_verify,
                "pending": sorted(pending_by_id.values(), key=_session_key),
                "exported_versions": exported_versions,
            }
            recorded = _record_failure_state(
                store,
                CAPTURE_STATE_OMNIGENT_SERVER,
                now=current_time,
                exc=failed_exc,
                base_interval=base_interval,
                scan=scan_snapshot,
                backlog_pending=len(pending_by_id) + (1 if scan_has_more else 0),
            )
            return {
                "status": "error",
                "error_category": recorded["last_error_category"],
                "remedy": recorded["remedy"],
                "action_required": recorded["action_required"],
                "pages_fetched": pages_fetched,
                "scanned": exported_this_tick + 1,
                "imported": imported,
                "skipped": skipped,
                "errors": errors,
            }

        # 5. Determine whether the entire scan is now complete.
        scan_complete = (not scan_has_more) and (not scan_needs_head_verify) and (not pending_by_id)
        if scan_complete:
            # Promote committed cursor safely to the highest exported item from this completed scan.
            if exported_versions:
                highest_ts = max(exported_versions.values())
                highest_ids = sorted(sid for sid, ts in exported_versions.items() if ts == highest_ts)
                if highest_ts > committed_ts:
                    committed_ts = highest_ts
                    committed_id = highest_ids[-1]
                    seen_at_watermark = set(highest_ids)
                    store.set_sync_cursor(target, {"updated_at": committed_ts, "id": committed_id})
                elif highest_ts == committed_ts:
                    seen_at_watermark.update(highest_ids)
                    if highest_ids[-1] > committed_id:
                        committed_id = highest_ids[-1]
                        store.set_sync_cursor(target, {"updated_at": committed_ts, "id": committed_id})
            _record_success_state(
                store,
                CAPTURE_STATE_OMNIGENT_SERVER,
                now=current_time,
                imported=imported,
                last_session_updated_at=committed_ts or None,
                seen_at_watermark=sorted(seen_at_watermark),
                scan={"active": False},
                backlog_pending=0,
                in_progress=False,
            )
            return {
                "status": "ok",
                "pages_fetched": pages_fetched,
                "scanned": exported_this_tick,
                "imported": imported,
                "skipped": skipped,
                "errors": 0,
                "backlog_pending": 0,
            }

        # Unfinished bounded scan: persist continuation and pending queue for the next tick.
        scan_snapshot = {
            "active": True,
            "next_after": scan_next_after,
            "has_more": scan_has_more,
            "needs_head_verify": scan_needs_head_verify,
            "pending": sorted(pending_by_id.values(), key=_session_key),
            "exported_versions": exported_versions,
        }
        backlog_count = len(pending_by_id) + (1 if scan_has_more else 0) + (1 if scan_needs_head_verify else 0)
        _record_success_state(
            store,
            CAPTURE_STATE_OMNIGENT_SERVER,
            now=current_time,
            imported=imported,
            last_session_updated_at=committed_ts or None,
            seen_at_watermark=sorted(seen_at_watermark),
            scan=scan_snapshot,
            backlog_pending=backlog_count,
            in_progress=True,
        )
        return {
            "status": "in_progress",
            "pages_fetched": pages_fetched,
            "scanned": exported_this_tick,
            "imported": imported,
            "skipped": skipped,
            "errors": 0,
            "backlog_pending": backlog_count,
        }


__all__ = [
    "CAPTURE_STATE_LOCAL",
    "CAPTURE_STATE_OMNIGENT_SERVER",
    "LEASE_CAPTURE_LOCAL",
    "LEASE_CAPTURE_OMNIGENT_SERVER",
    "SCHEDULER_STATE_KEY",
    "capture_local_tick",
    "capture_omnigent_server_tick",
    "classify_capture_error",
    "compute_backoff_seconds",
    "import_local_omnigent_db",
    "import_omnigent_server_manual",
    "source_lease",
]
