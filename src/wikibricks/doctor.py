"""Read-only, offline-by-default diagnostic health report shared by CLI and browser."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Literal

import yaml

from wikibricks.capture import (
    CAPTURE_STATE_LOCAL,
    CAPTURE_STATE_OMNIGENT_SERVER,
    SCHEDULER_STATE_KEY,
)
from wikibricks.config import WikiBricksConfig, load_config
from wikibricks.storage.targets import is_postgres_target

StatusCode = Literal["ok", "warning", "error", "unknown", "disabled"]

_EXPECTED_SQLITE_MIGRATIONS = 6
_EXPECTED_POSTGRES_MIGRATIONS = 8
_CLIENT_CONFIG_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("cursor", "json", ".cursor/mcp.json", "mcpServers"),
    ("claude", "json", ".claude.json", "mcpServers"),
    ("kimi", "json", ".kimi/mcp.json", "mcpServers"),
    ("kiro", "json", ".kiro/settings/mcp.json", "mcpServers"),
    ("qwen", "json", ".qwen/settings.json", "mcpServers"),
    ("opencode", "json", ".config/opencode/opencode.json", "mcp"),
    ("goose", "yaml", ".config/goose/config.yaml", "extensions"),
    ("hermes", "yaml", ".hermes/config.yaml", "mcp_servers"),
)

# Session runtimes (metadata.omnigent_harness, else sessions.harness) that count as each client.
_CLIENT_RUNTIMES: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "claude-native", "claude-sdk", "claude-native-ui"),
    "codex": ("codex", "codex-native", "codex-native-ui"),
    "cursor": ("cursor", "cursor-native"),
}


def _observed_sessions(name: str, sessions_by_runtime: Mapping[str, Any]) -> int:
    runtimes = _CLIENT_RUNTIMES.get(name, (name,))
    return sum(int((sessions_by_runtime.get(r) or {}).get("session_count", 0)) for r in runtimes)


def _installed_version() -> str:
    try:
        return package_version("wikibricks")
    except PackageNotFoundError:
        return "0.0.0-dev"


def _iso_from_epoch(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _pg_table_exists(conn: Any, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table,),
    ).fetchone()
    return row is not None


def _read_sync_state(conn: Any, *, is_pg: bool) -> dict[str, dict[str, Any]]:
    exists = _pg_table_exists(conn, "sync_state") if is_pg else _sqlite_table_exists(conn, "sync_state")
    if not exists:
        return {}
    rows = conn.execute("SELECT target, cursor FROM sync_state").fetchall()
    result: dict[str, dict[str, Any]] = {}
    for target, raw_cursor in rows:
        if isinstance(raw_cursor, str):
            try:
                parsed = json.loads(raw_cursor)
            except json.JSONDecodeError:
                parsed = {}
        elif isinstance(raw_cursor, Mapping):
            parsed = dict(raw_cursor)
        else:
            parsed = {}
        if isinstance(parsed, dict):
            result[str(target)] = parsed
    return result


def _inspect_database_sqlite(
    db_path: Path, *, integrity: bool = True
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inspect a SQLite database strictly read-only without creating or migrating it.

    ``integrity=False`` skips the full-file ``PRAGMA quick_check`` (seconds on a multi-GB store)
    and reports ``integrity: not_checked`` instead of claiming ``ok``.
    """
    if not db_path.exists():
        return (
            {
                "status": "error",
                "backend": "sqlite",
                "exists": False,
                "accessible": False,
                "schema_migrations": 0,
                "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
                "latest_migration": None,
                "reason": "database_missing",
                "remedy": "Run 'wikibricks init' to initialize the local memory database.",
            },
            {},
        )

    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=500")
        if integrity:
            quick = conn.execute("PRAGMA quick_check").fetchone()
            integrity_ok = bool(quick and quick[0] == "ok")
            integrity_state = "ok" if integrity_ok else "failed"
        else:
            integrity_ok = True
            integrity_state = "not_checked"

        migrations: list[str] = []
        if _sqlite_table_exists(conn, "schema_migrations"):
            migrations = [
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM schema_migrations ORDER BY name"
                ).fetchall()
            ]
        has_core = _sqlite_table_exists(conn, "pages") and _sqlite_table_exists(conn, "sessions")

        if not integrity_ok:
            db_section = {
                "status": "error",
                "backend": "sqlite",
                "exists": True,
                "accessible": True,
                "integrity": integrity_state,
                "schema_migrations": len(migrations),
                "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
                "latest_migration": migrations[-1] if migrations else None,
                "reason": "integrity_failed",
                "remedy": "Restore from a clean backup using 'wikibricks restore' before writing.",
            }
            return db_section, {}

        if not has_core:
            db_section = {
                "status": "error",
                "backend": "sqlite",
                "exists": True,
                "accessible": True,
                "integrity": integrity_state,
                "schema_migrations": len(migrations),
                "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
                "latest_migration": migrations[-1] if migrations else None,
                "reason": "schema_uninitialized",
                "remedy": "Run 'wikibricks init' to apply initial local schema migrations.",
            }
            return db_section, {}

        metrics = _collect_db_metrics(conn, is_pg=False)
        schema_behind = len(migrations) < _EXPECTED_SQLITE_MIGRATIONS
        db_section = {
            "status": "warning" if schema_behind else "ok",
            "backend": "sqlite",
            "exists": True,
            "accessible": True,
            "integrity": integrity_state,
            "schema_migrations": len(migrations),
            "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
            "latest_migration": migrations[-1] if migrations else None,
            "page_count": metrics["page_count"],
            "session_count": metrics["session_count"],
            "remedy": (
                "Run 'wikibricks init' to apply newer read/write schema migrations."
                if schema_behind
                else None
            ),
        }
        return db_section, metrics
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        is_busy = "locked" in msg or "busy" in msg
        return (
            {
                "status": "error",
                "backend": "sqlite",
                "exists": True,
                "accessible": False,
                "schema_migrations": 0,
                "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
                "latest_migration": None,
                "reason": "database_busy" if is_busy else "database_unreadable",
                "remedy": (
                    "Database is locked by another process; wait for the active operation to complete."
                    if is_busy
                    else "Verify database file permissions and schema integrity."
                ),
            },
            {},
        )
    except sqlite3.DatabaseError:
        return (
            {
                "status": "error",
                "backend": "sqlite",
                "exists": True,
                "accessible": False,
                "schema_migrations": 0,
                "expected_migrations": _EXPECTED_SQLITE_MIGRATIONS,
                "latest_migration": None,
                "reason": "database_corrupt",
                "remedy": "Database file is not a valid SQLite store; restore from a backup.",
            },
            {},
        )
    finally:
        if conn is not None:
            conn.close()


def _inspect_database_postgres(
    database_url: str, *, integrity: bool = True
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inspect a PostgreSQL store strictly read-only without running migrations."""
    try:
        import psycopg

        with psycopg.connect(database_url, connect_timeout=3) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            migrations: list[str] = []
            if _pg_table_exists(conn, "schema_migrations"):
                migrations = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM schema_migrations ORDER BY name"
                    ).fetchall()
                ]
            has_core = _pg_table_exists(conn, "pages") and _pg_table_exists(conn, "sessions")
            if not has_core:
                return (
                    {
                        "status": "error",
                        "backend": "postgres",
                        "exists": True,
                        "accessible": True,
                        "schema_migrations": len(migrations),
                        "expected_migrations": _EXPECTED_POSTGRES_MIGRATIONS,
                        "latest_migration": migrations[-1] if migrations else None,
                        "reason": "schema_uninitialized",
                        "remedy": "Run 'wikibricks init' against this database to apply migrations.",
                    },
                    {},
                )
            metrics = _collect_db_metrics(conn, is_pg=True)
            schema_behind = len(migrations) < _EXPECTED_POSTGRES_MIGRATIONS
            return (
                {
                    "status": "warning" if schema_behind else "ok",
                    "backend": "postgres",
                    "exists": True,
                    "accessible": True,
                    "integrity": "ok" if integrity else "not_checked",
                    "schema_migrations": len(migrations),
                    "expected_migrations": _EXPECTED_POSTGRES_MIGRATIONS,
                    "latest_migration": migrations[-1] if migrations else None,
                    "page_count": metrics["page_count"],
                    "session_count": metrics["session_count"],
                    "remedy": (
                        "Run 'wikibricks init' to apply newer schema migrations."
                        if schema_behind
                        else None
                    ),
                },
                metrics,
            )
    except Exception:
        return (
            {
                "status": "error",
                "backend": "postgres",
                "exists": False,
                "accessible": False,
                "schema_migrations": 0,
                "expected_migrations": _EXPECTED_POSTGRES_MIGRATIONS,
                "latest_migration": None,
                "reason": "database_unreachable",
                "remedy": "Check that the configured PostgreSQL service is running and reachable.",
            },
            {},
        )


def _collect_db_metrics(conn: Any, *, is_pg: bool) -> dict[str, Any]:
    """Collect strictly bounded aggregate counts without scanning transcript or page bodies."""
    table_exists = _pg_table_exists if is_pg else _sqlite_table_exists

    page_count = int(
        conn.execute(
            "SELECT count(*) FROM pages WHERE status = 'active' "
            "AND path NOT LIKE '\\_meta/%' ESCAPE '\\'"
        ).fetchone()[0]
    )
    session_count = int(conn.execute("SELECT count(*) FROM sessions").fetchone()[0])

    newest_session_row = conn.execute(
        "SELECT max(COALESCE(source_updated_at, updated_at)), max(updated_at) FROM sessions"
    ).fetchone()
    last_session_source_at = _iso_from_epoch(newest_session_row[0]) if newest_session_row else None
    last_session_ingested_at = _iso_from_epoch(newest_session_row[1]) if newest_session_row else None

    # Bounded session runtime breakdown (distinguishing standalone cursor from omnigent cursor-native).
    sessions_by_runtime: dict[str, dict[str, Any]] = {}
    if is_pg:
        runtime_rows = conn.execute(
            "SELECT COALESCE(NULLIF(metadata->>'omnigent_harness', ''), harness) AS runtime, "
            "count(*), max(COALESCE(source_updated_at, updated_at)) "
            "FROM sessions GROUP BY runtime ORDER BY runtime LIMIT 50"
        ).fetchall()
    else:
        runtime_rows = conn.execute(
            "SELECT COALESCE(NULLIF(json_extract(metadata, '$.omnigent_harness'), ''), harness) AS runtime, "
            "count(*), max(COALESCE(source_updated_at, updated_at)) "
            "FROM sessions GROUP BY runtime ORDER BY runtime LIMIT 50"
        ).fetchall()
    for runtime, count, latest_ts in runtime_rows:
        sessions_by_runtime[str(runtime or "unknown")] = {
            "session_count": int(count),
            "last_activity_at": _iso_from_epoch(latest_ts),
        }

    # Bounded observed tool-name aggregates (never reads query or details fields).
    tool_activity: dict[str, dict[str, Any]] = {}
    total_tool_events = 0
    last_tool_event_at: str | None = None
    if table_exists(conn, "operations"):
        op_rows = conn.execute(
            "SELECT op_type, count(*), max(created_at) "
            "FROM operations GROUP BY op_type ORDER BY op_type LIMIT 50"
        ).fetchall()
        for op_type, count, latest_ts in op_rows:
            iso_ts = _iso_from_epoch(latest_ts)
            tool_activity[str(op_type)] = {
                "count": int(count),
                "last_seen_at": iso_ts,
            }
            total_tool_events += int(count)
            if iso_ts and (last_tool_event_at is None or iso_ts > last_tool_event_at):
                last_tool_event_at = iso_ts

    # Pending sync outbox backlog.
    pending_outbox = 0
    if table_exists(conn, "sync_outbox"):
        pending_outbox = int(
            conn.execute(
                "SELECT count(*) FROM sync_outbox WHERE acknowledged_at IS NULL"
            ).fetchone()[0]
        )

    # Pending review groups and pending conflicts (aggregate counts only).
    pending_groups = 0
    pending_conflicts = 0
    if table_exists(conn, "curation_runs") and table_exists(conn, "curation_patches"):
        has_receipts = table_exists(conn, "curation_receipts")
        if has_receipts:
            pending_groups = int(
                conn.execute(
                    "SELECT count(*) FROM ("
                    "  SELECT DISTINCT p.run_id, p.group_id "
                    "  FROM curation_patches p "
                    "  JOIN curation_runs r ON r.run_id = p.run_id "
                    "  LEFT JOIN curation_receipts rc ON rc.patch_id = p.patch_id "
                    "  WHERE r.received_at IS NOT NULL AND r.applied_at IS NULL "
                    "    AND (rc.patch_id IS NULL "
                    "         OR rc.status NOT IN ('applied', 'unchanged', 'kept_local', 'skipped'))"
                    ") pending_g"
                ).fetchone()[0]
            )
        else:
            pending_groups = int(
                conn.execute(
                    "SELECT count(*) FROM ("
                    "  SELECT DISTINCT p.run_id, p.group_id "
                    "  FROM curation_patches p "
                    "  JOIN curation_runs r ON r.run_id = p.run_id "
                    "  WHERE r.received_at IS NOT NULL AND r.applied_at IS NULL"
                    ") pending_g"
                ).fetchone()[0]
            )
    if table_exists(conn, "curation_conflicts"):
        pending_conflicts = int(
            conn.execute(
                "SELECT count(*) FROM curation_conflicts WHERE status = 'pending'"
            ).fetchone()[0]
        )

    sync_state = _read_sync_state(conn, is_pg=is_pg)

    return {
        "page_count": page_count,
        "session_count": session_count,
        "last_session_source_at": last_session_source_at,
        "last_session_ingested_at": last_session_ingested_at,
        "sessions_by_runtime": sessions_by_runtime,
        "tool_activity": tool_activity,
        "total_tool_events": total_tool_events,
        "last_tool_event_at": last_tool_event_at,
        "pending_outbox": pending_outbox,
        "pending_groups": pending_groups,
        "pending_conflicts": pending_conflicts,
        "sync_state": sync_state,
    }


def _inspect_client_configs(
    home: Path,
    *,
    total_tool_events: int,
    sessions_by_runtime: Mapping[str, Any],
) -> dict[str, Any]:
    """Inspect install manifest and local MCP client configs strictly read-only without leaking paths."""
    manifest_path = home / ".wikibricks" / "omnigent-install.json"
    manifest: dict[str, Any] = {}
    manifest_status: StatusCode = "unknown"
    manifest_remedy: str | None = None

    if manifest_path.exists():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                manifest = raw
                manifest_status = "ok"
            else:
                manifest_status = "error"
                manifest_remedy = "Re-run 'wikibricks install' to regenerate the installer manifest."
        except (OSError, json.JSONDecodeError):
            manifest_status = "error"
            manifest_remedy = "Installer manifest is invalid JSON; re-run 'wikibricks install'."
    else:
        manifest_status = "unknown"
        manifest_remedy = "Run 'wikibricks install' to register detected local MCP clients."

    manifest_harnesses = manifest.get("harnesses") if isinstance(manifest.get("harnesses"), dict) else {}
    clients: dict[str, dict[str, Any]] = {}
    any_error = manifest_status == "error"
    any_configured = False

    for name, fmt, rel_path, section_key in _CLIENT_CONFIG_SPECS:
        cfg_path = home / rel_path
        in_manifest = name in manifest_harnesses
        if not cfg_path.exists() and not in_manifest:
            continue

        client_status: StatusCode = "unknown"
        configured = False
        remedy: str | None = None
        note: str | None = None

        if cfg_path.exists():
            try:
                text = cfg_path.read_text(encoding="utf-8")
                parsed = json.loads(text) if fmt == "json" else yaml.safe_load(text)
                if parsed is None:
                    parsed = {}
                if not isinstance(parsed, dict):
                    raise ValueError("top-level not mapping")
                section = parsed.get(section_key)
                if section is not None and not isinstance(section, dict):
                    raise ValueError("mcp section not mapping")
                servers = section if isinstance(section, dict) else {}
                has_wb = "wikibricks" in servers or any(
                    isinstance(v, dict)
                    and isinstance(v.get("command"), str)
                    and Path(v["command"]).name == "wikibricks-mcp"
                    for v in servers.values()
                )
                if has_wb:
                    configured = True
                    any_configured = True
                    observed = _observed_sessions(name, sessions_by_runtime)
                    client_status = "ok" if total_tool_events > 0 or observed > 0 else "unknown"
                    if observed > 0:
                        noun = "session" if observed == 1 else "sessions"
                        note = f"Configured; {observed} {noun} observed."
                    else:
                        note = (
                            "Configured; no sessions observed yet "
                            "(lack of recorded events does not prove non-use or live connection)."
                        )
                else:
                    client_status = "warning"
                    remedy = f"Run 'wikibricks install' or add wikibricks to your {name} MCP config."
            except (OSError, json.JSONDecodeError, yaml.YAMLError, ValueError):
                client_status = "error"
                any_error = True
                remedy = f"Fix malformed {fmt.upper()} in your {name} MCP configuration file."
        elif in_manifest:
            manifest_note = str(manifest_harnesses.get(name) or "")
            if "conflict" in manifest_note.lower():
                client_status = "warning"
                remedy = f"Review your manual {name} MCP server entry so it points to wikibricks-mcp."
            elif "not installed" in manifest_note.lower():
                client_status = "disabled"
                note = "Optional client binary not installed."
            else:
                configured = True
                any_configured = True
                client_status = "ok" if total_tool_events > 0 else "unknown"
                note = (
                    "Recorded in install manifest (manifest alone does not prove an active live connection)."
                )

        clients[name] = {
            "status": client_status,
            "configured": configured,
            "observed_sessions": _observed_sessions(name, sessions_by_runtime),
            "note": note,
            "remedy": remedy,
        }

    # Include CLI-configured harnesses from manifest (codex, pi, debby, polly) without inventing live state.
    for name in ("codex", "pi", "debby", "polly"):
        if name not in manifest_harnesses or name in clients:
            continue
        desc = str(manifest_harnesses.get(name) or "")
        if "not installed" in desc.lower():
            clients[name] = {
                "status": "disabled",
                "configured": False,
                "observed_sessions": _observed_sessions(name, sessions_by_runtime),
                "note": "Optional client not installed.",
                "remedy": None,
            }
        else:
            any_configured = True
            observed = _observed_sessions(name, sessions_by_runtime)
            if observed > 0:
                noun = "session" if observed == 1 else "sessions"
                note = f"Configured via install manifest; {observed} {noun} observed."
            else:
                note = (
                    "Configured via install manifest; no sessions observed yet "
                    "(lack of recorded events does not prove non-use)."
                )
            clients[name] = {
                "status": "ok" if total_tool_events > 0 or observed > 0 else "unknown",
                "configured": True,
                "observed_sessions": observed,
                "note": note,
                "remedy": None,
            }

    section_status: StatusCode
    if any_error:
        section_status = "error"
    elif any_configured:
        section_status = "ok" if total_tool_events > 0 else "unknown"
    else:
        section_status = "unknown"

    return {
        "status": section_status,
        "manifest_status": manifest_status,
        "manifest_mode": manifest.get("mode") if isinstance(manifest.get("mode"), str) else None,
        "manifest_remedy": manifest_remedy,
        "clients": clients,
        "remedy": next(
            (c["remedy"] for c in clients.values() if c.get("status") == "error" and c.get("remedy")),
            manifest_remedy,
        ),
    }


def _summarize_capture_source(
    *,
    name: str,
    enabled: bool,
    state: Mapping[str, Any],
) -> dict[str, Any]:
    last_attempt = _iso_from_epoch(state.get("last_attempt_at"))
    last_success = _iso_from_epoch(state.get("last_success_at"))
    last_session_updated = _iso_from_epoch(state.get("last_session_updated_at"))
    next_retry = _iso_from_epoch(state.get("next_retry_at"))
    failures = int(state.get("consecutive_failures") or 0)
    backlog = int(state.get("backlog_pending") or 0)
    error_cat = state.get("last_error_category") if isinstance(state.get("last_error_category"), str) else None
    remedy = state.get("remedy") if isinstance(state.get("remedy"), str) else None

    if not enabled:
        return {
            "source": name,
            "enabled": False,
            "status": "disabled",
            "last_attempt_at": last_attempt,
            "last_success_at": last_success,
            "last_session_updated_at": last_session_updated,
            "backlog_pending": 0,
            "consecutive_failures": 0,
            "next_retry_at": None,
            "last_error_category": None,
            "remedy": None,
        }

    raw_status = str(state.get("status") or "")
    if raw_status == "error" or failures > 0:
        status: StatusCode = "error"
    elif raw_status == "in_progress" or backlog > 0:
        status = "warning"
    elif last_success is not None:
        status = "ok"
    else:
        status = "unknown"

    return {
        "source": name,
        "enabled": True,
        "status": status,
        "last_attempt_at": last_attempt,
        "last_success_at": last_success,
        "last_session_updated_at": last_session_updated,
        "backlog_pending": backlog,
        "consecutive_failures": failures,
        "next_retry_at": next_retry,
        "last_error_category": error_cat,
        "remedy": remedy,
    }


def _summarize_sync_section(
    *,
    config: WikiBricksConfig,
    pending_outbox: int,
    sync_state: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    remote = sync_state.get("automation:lakebase-sync") or {}
    # `sync lakebase --profile P --project N` works without a config entry, so a recorded run counts too.
    configured = bool((config.sync_profile and config.sync_project) or remote)
    local_maint = sync_state.get("automation:local-maintenance") or {}

    last_remote_attempt = _iso_from_epoch(remote.get("attempted_at"))
    last_remote_success = _iso_from_epoch(remote.get("last_success_at") or remote.get("completed_at"))
    next_retry = _iso_from_epoch(remote.get("next_retry_at"))
    failures = int(remote.get("consecutive_failures") or 0)
    last_error_cat = remote.get("last_error_category") if isinstance(remote.get("last_error_category"), str) else None
    remote_remedy = remote.get("remedy") if isinstance(remote.get("remedy"), str) else None

    if not configured:
        status: StatusCode = "disabled"
        remedy = None
    elif remote.get("last_status") == "error" or failures > 0:
        status = "error"
        remedy = remote_remedy or "Remote archive sync failed on its last attempt; check credentials or network."
    elif last_remote_success is not None:
        status = "warning" if pending_outbox > 0 else "ok"
        remedy = (
            f"{pending_outbox} outbox entries queued for the next sync cycle."
            if pending_outbox > 0
            else None
        )
    else:
        status = "unknown"
        remedy = "Configured remote sync has not recorded a completed run yet."

    return {
        "status": status,
        "configured": configured,
        "pending_outbox": pending_outbox,
        "last_attempt_at": last_remote_attempt,
        "last_success_at": last_remote_success,
        "consecutive_failures": failures,
        "next_retry_at": next_retry,
        "last_error_category": last_error_cat,
        "remedy": remedy,
        "local_maintenance": {
            "status": (
                "error"
                if local_maint.get("last_status") == "error"
                else ("ok" if (local_maint.get("last_success_at") or local_maint.get("completed_at")) else "unknown")
            ),
            "last_success_at": _iso_from_epoch(
                local_maint.get("last_success_at") or local_maint.get("completed_at")
            ),
        },
    }


def build_doctor_report(
    target: str | Path | None = None,
    *,
    config: WikiBricksConfig | None = None,
    home: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    now: float | None = None,
    integrity: bool = True,
) -> dict[str, Any]:
    """Build the shared read-only, offline health report for CLI and browser.

    ``integrity=False`` skips the SQLite integrity scan; the database then reports
    ``integrity: not_checked`` without affecting overall status.
    """
    current_time = now if now is not None else datetime.now(timezone.utc).timestamp()
    generated_at = datetime.fromtimestamp(current_time, tz=timezone.utc).isoformat()
    resolved_home = (home or Path.home()).expanduser().resolve()
    which_fn = which or shutil.which

    active_config = config
    if active_config is None:
        try:
            active_config = load_config(home=resolved_home)
        except Exception:
            active_config = load_config(home=resolved_home, environ={})

    resolved_target = target if target is not None else (active_config.database_url or active_config.database_path)

    if is_postgres_target(resolved_target):
        db_section, metrics = _inspect_database_postgres(str(resolved_target), integrity=integrity)
    else:
        db_section, metrics = _inspect_database_sqlite(Path(resolved_target), integrity=integrity)

    sync_state = metrics.get("sync_state", {})
    total_tool_events = int(metrics.get("total_tool_events", 0))
    sessions_by_runtime = metrics.get("sessions_by_runtime", {})

    clients_section = _inspect_client_configs(
        resolved_home,
        total_tool_events=total_tool_events,
        sessions_by_runtime=sessions_by_runtime,
    )

    # Observed tool activity section.
    if not db_section.get("accessible"):
        activity_section: dict[str, Any] = {
            "status": "unknown",
            "total_tool_events": 0,
            "last_tool_event_at": None,
            "tool_counts": {},
            "sessions_by_runtime": {},
            "note": "Database not accessible; observed activity unknown.",
        }
    elif total_tool_events > 0:
        activity_section = {
            "status": "ok",
            "total_tool_events": total_tool_events,
            "last_tool_event_at": metrics.get("last_tool_event_at"),
            "tool_counts": metrics.get("tool_activity", {}),
            "sessions_by_runtime": sessions_by_runtime,
            "note": "Observed local WikiBricks tool activity recorded in operations log.",
        }
    else:
        activity_section = {
            "status": "unknown",
            "total_tool_events": 0,
            "last_tool_event_at": None,
            "tool_counts": {},
            "sessions_by_runtime": sessions_by_runtime,
            "note": "No tool events recorded yet; absence of events does not prove non-use.",
        }

    # Capture sources + scheduler visibility.
    local_source = _summarize_capture_source(
        name="local",
        enabled=active_config.capture_local_enabled,
        state=sync_state.get(CAPTURE_STATE_LOCAL) or {},
    )
    server_source = _summarize_capture_source(
        name="omnigent_server",
        enabled=active_config.capture_omnigent_server_enabled,
        state=sync_state.get(CAPTURE_STATE_OMNIGENT_SERVER) or {},
    )
    sched_raw = sync_state.get(SCHEDULER_STATE_KEY) or {}
    sched_last_tick = _iso_from_epoch(sched_raw.get("last_tick_at"))
    any_capture_enabled = active_config.capture_local_enabled or active_config.capture_omnigent_server_enabled
    sched_poll = int(sched_raw.get("poll_seconds") or active_config.automation_poll_seconds)
    if not any_capture_enabled:
        scheduler_status: StatusCode = "disabled"
        scheduler_note = "Incremental capture schedules are off by default; enable explicitly in config."
    elif sched_raw.get("last_tick_at") and (
        current_time - float(sched_raw["last_tick_at"])
    ) <= max(sched_poll * 2, 600):
        scheduler_status = "ok"
        scheduler_note = "MCP background scheduler was recently active."
    else:
        scheduler_status = "unknown"
        scheduler_note = (
            "No recent MCP scheduler tick seen; capture runs only while an MCP client is active."
        )

    capture_statuses = [local_source["status"], server_source["status"]]
    if "error" in capture_statuses:
        capture_status: StatusCode = "error"
    elif "warning" in capture_statuses:
        capture_status = "warning"
    elif any_capture_enabled and "ok" in capture_statuses:
        capture_status = "ok"
    elif any_capture_enabled:
        capture_status = "unknown"
    else:
        capture_status = "disabled"

    capture_section = {
        "status": capture_status,
        "scheduler": {
            "status": scheduler_status,
            "last_seen_at": sched_last_tick,
            "interval_seconds": active_config.capture_interval_seconds,
            "note": scheduler_note,
        },
        "last_session_source_at": metrics.get("last_session_source_at"),
        "last_session_ingested_at": metrics.get("last_session_ingested_at"),
        "sources": {
            "local": local_source,
            "omnigent_server": server_source,
        },
    }

    sync_section = _summarize_sync_section(
        config=active_config,
        pending_outbox=int(metrics.get("pending_outbox", 0)),
        sync_state=sync_state,
    )

    pending_groups = int(metrics.get("pending_groups", 0))
    pending_conflicts = int(metrics.get("pending_conflicts", 0))
    if pending_groups > 0 or pending_conflicts > 0:
        review_status: StatusCode = "warning"
    elif db_section.get("accessible"):
        review_status = "ok"
    else:
        review_status = "unknown"
    review_section: dict[str, Any] = {
        "status": review_status,
        "pending_groups": pending_groups,
        "pending_conflicts": pending_conflicts,
        "remedy": (
            "Inspect pending curation groups via '/review' or 'wikibricks sync review RUN_ID GROUP_ID'."
            if (pending_groups > 0 or pending_conflicts > 0)
            else None
        ),
    }

    optional_tools = {
        "graphviz_dot": {
            "status": "ok" if which_fn("dot") else "warning",
            "available": bool(which_fn("dot")),
            "note": (
                "Graphviz dot is available for graph layout."
                if which_fn("dot")
                else "Optional: Graphviz dot is not on PATH; built-in SVG fallback renderer is used."
            ),
        },
        "omnigent_cli": {
            "status": "ok" if which_fn("omnigent") else "warning",
            "available": bool(which_fn("omnigent")),
            "note": (
                "Omnigent CLI is on PATH for optional continuation and export."
                if which_fn("omnigent")
                else "Optional: Omnigent CLI is not on PATH; standalone clients and copyable briefs work offline."
            ),
        },
    }

    core_statuses = [
        db_section["status"],
        clients_section["status"],
        capture_section["status"],
        sync_section["status"],
    ]
    if "error" in core_statuses:
        overall_status: StatusCode = "error"
    elif "warning" in core_statuses or review_section["status"] == "warning":
        overall_status = "warning"
    else:
        overall_status = "ok"

    usable_local = bool(db_section.get("accessible")) and db_section["status"] != "error"
    has_actionable_error = overall_status == "error"

    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "installed_version": _installed_version(),
        "overall_status": overall_status,
        "usable_local": usable_local,
        "exit_code": 1 if has_actionable_error else 0,
        "database": db_section,
        "clients": clients_section,
        "observed_activity": activity_section,
        "capture": capture_section,
        "sync": sync_section,
        "review": review_section,
        "optional_tools": optional_tools,
    }


def render_doctor_text(report: Mapping[str, Any]) -> str:
    """Render a concise, safe plain-text summary of the doctor report."""
    lines = [
        f"WikiBricks Doctor (v{report.get('installed_version')}) - overall: {report.get('overall_status')}",
        f"Checked at: {report.get('generated_at')}",
        "",
    ]
    db = report["database"]
    lines.append(
        f"[database] {db['status']} (backend={db['backend']}, accessible={db['accessible']}, "
        f"migrations={db['schema_migrations']}/{db['expected_migrations']})"
    )
    if db.get("remedy"):
        lines.append(f"  remedy: {db['remedy']}")

    clients = report["clients"]
    lines.append(
        f"[clients] {clients['status']} (manifest={clients['manifest_status']}, "
        f"detected={len(clients['clients'])})"
    )
    for name, info in sorted(clients["clients"].items()):
        lines.append(
            f"  - {name}: {info['status']} "
            f"(configured={info['configured']}, sessions={info['observed_sessions']})"
        )
        if info.get("remedy"):
            lines.append(f"    remedy: {info['remedy']}")

    act = report["observed_activity"]
    lines.append(
        f"[observed_activity] {act['status']} (tool_events={act['total_tool_events']}, "
        f"last_tool_event={act.get('last_tool_event_at') or 'none'})"
    )

    cap = report["capture"]
    lines.append(
        f"[capture] {cap['status']} (scheduler={cap['scheduler']['status']}, "
        f"last_session_update={cap.get('last_session_source_at') or 'none'})"
    )
    for name, src in cap["sources"].items():
        lines.append(
            f"  - {name}: {src['status']} (enabled={src['enabled']}, "
            f"last_poll={src.get('last_success_at') or 'none'}, "
            f"last_session={src.get('last_session_updated_at') or 'none'}, "
            f"backlog={src['backlog_pending']})"
        )
        if src.get("remedy"):
            lines.append(f"    remedy: {src['remedy']}")

    sync = report["sync"]
    lines.append(
        f"[sync] {sync['status']} (configured={sync['configured']}, "
        f"pending_outbox={sync['pending_outbox']}, "
        f"last_success={sync.get('last_success_at') or 'none'}, "
        f"local_maintenance={sync['local_maintenance']['status']})"
    )
    if sync.get("remedy"):
        lines.append(f"  remedy: {sync['remedy']}")

    review = report["review"]
    lines.append(
        f"[review] {review['status']} (pending_groups={review['pending_groups']}, "
        f"pending_conflicts={review['pending_conflicts']})"
    )
    if review.get("remedy"):
        lines.append(f"  remedy: {review['remedy']}")

    tools = report["optional_tools"]
    lines.append(
        "[optional_tools] "
        + ", ".join(f"{name}={info['status']}" for name, info in sorted(tools.items()))
    )
    return "\n".join(lines)


__all__ = ["build_doctor_report", "render_doctor_text"]
