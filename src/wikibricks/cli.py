"""Command-line interface for local WikiBricks and explicit remote sync."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from uuid import UUID

from wikibricks.adapters.jsonl import iter_jsonl_sessions
from wikibricks.adapters.meeting_notes import iter_note_files, note_to_session
from wikibricks.adapters.omnigent import (
    conversation_to_session,
    is_syncable_conversation,
    load_conversations,
)
from wikibricks.adapters.omnigent_export import export_to_session
from wikibricks.omnigent_server import export_session, list_sessions, resolve_token
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks.storage.targets import is_postgres_target

if TYPE_CHECKING:
    from wikibricks.config import WikiBricksConfig

DEFAULT_OMNIGENT_DB = Path.home() / ".omnigent" / "chat.db"


def _store(target: str | Path | None):
    if is_postgres_target(target):
        from wikibricks.postgres_store import PostgresStore

        return PostgresStore(target)
    return SQLiteStore(target)


def _target(args: argparse.Namespace) -> str | Path:
    return args.database_url or args.database_path


def import_omnigent(
    *,
    database_url: str | Path | None,
    db_path: Path,
    user_id: str,
    since_days: int = 0,
    limit: int = 0,
) -> dict[str, int]:
    if not db_path.exists():
        raise FileNotFoundError(f"Omnigent store not found: {db_path}")
    store = _store(database_url)
    store.migrate()
    target = f"omnigent:{db_path.resolve()}"
    saved = store.get_sync_cursor(target)
    cursor = None
    if "updated_at" in saved and "conversation_id" in saved:
        cursor = (int(saved["updated_at"]), str(saved["conversation_id"]))
    since_epoch = int(time.time() - since_days * 86400) if since_days else None
    conversations = load_conversations(
        db_path,
        cursor=cursor,
        since_epoch=since_epoch,
        limit=limit,
    )
    result = {"scanned": len(conversations), "imported": 0, "skipped": 0, "errors": 0}
    last_cursor = cursor
    for conversation in conversations:
        try:
            if is_syncable_conversation(conversation):
                record = conversation_to_session(conversation, user_id=user_id)
                store.ingest_session(record)
                result["imported"] += 1
            else:
                result["skipped"] += 1
            last_cursor = (
                int(conversation.get("updated_at") or 0),
                str(conversation["conversation_id"]),
            )
        except Exception as exc:
            result["errors"] += 1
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
    return result


def import_jsonl(
    *,
    database_url: str | Path | None,
    source: Path,
) -> dict[str, int]:
    store = _store(database_url)
    store.migrate()
    result = {"scanned": 0, "imported": 0, "errors": 0}
    with source.open() as handle:
        for line in handle:
            if not line.strip():
                continue
            result["scanned"] += 1
            try:
                record = next(iter_jsonl_sessions([line]))
                store.ingest_session(record)
                result["imported"] += 1
            except Exception as exc:
                result["errors"] += 1
                print(f"line {result['scanned']}: {exc}", file=sys.stderr)
    return result


def import_notes(
    *,
    database_url: str | Path | None,
    source: Path,
    user_id: str,
) -> dict[str, int]:
    store = _store(database_url)
    store.migrate()
    result = {"scanned": 0, "imported": 0, "errors": 0}
    for note in iter_note_files(source):
        result["scanned"] += 1
        try:
            store.ingest_session(note_to_session(note, user_id=user_id, root=source))
            result["imported"] += 1
        except Exception as exc:
            result["errors"] += 1
            print(f"{note}: {exc}", file=sys.stderr)
    return result


def import_omnigent_server(
    *,
    database_url: str | Path | None,
    server: str,
    profile: str,
    user_id: str,
    since_days: int = 0,
    limit: int = 0,
) -> dict[str, int]:
    store = _store(database_url)
    store.migrate()
    target = f"omnigent-server:{server}"
    saved = store.get_sync_cursor(target)
    token = resolve_token(profile)
    try:
        listed_sessions = list_sessions(server, token)
    except HTTPError as error:
        if error.code not in (401, 403):
            raise
        token = resolve_token(profile)
        listed_sessions = list_sessions(server, token)
    since_epoch = int(time.time() - since_days * 86400) if since_days else None

    def source_updated_at(session: dict[str, Any]) -> int:
        try:
            return int(session.get("updated_at") or 0)
        except (TypeError, ValueError):
            return 0

    cursor = (int(saved.get("updated_at") or 0), str(saved.get("id") or ""))

    def key(session: dict[str, Any]) -> tuple[int, str]:
        return (source_updated_at(session), str(session.get("id") or ""))

    selected = [
        session
        for session in listed_sessions
        if source_updated_at(session) > 0
        and (
            key(session) > cursor
            or (since_epoch is not None and source_updated_at(session) >= since_epoch)
        )
    ]
    selected.sort(key=key)
    if limit:
        selected = selected[:limit]

    result = {"scanned": len(selected), "imported": 0, "skipped": 0, "errors": 0}
    for session in selected:
        updated_at, session_id = key(session)
        try:
            record = export_to_session(
                export_session(server, session_id),
                user_id=user_id,
                server=server,
                list_metadata=session,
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
        if key(session) > cursor:
            cursor = key(session)
            store.set_sync_cursor(target, {"updated_at": updated_at, "id": session_id})
    return result


def _print_json(value: Any) -> None:
    print(json.dumps(value, default=str, indent=2))


def build_parser(config: "WikiBricksConfig | None" = None) -> argparse.ArgumentParser:
    if config is None:
        from wikibricks.config import load_config

        config = load_config()
    parser = argparse.ArgumentParser(prog="wikibricks")
    parser.add_argument(
        "--database-url",
        default=config.database_url,
        help="Optional PostgreSQL connection URL",
    )
    parser.add_argument("--database-path", type=Path, default=config.database_path)
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Initialize the local memory database")
    init.set_defaults(handler=_command_init)

    install = commands.add_parser("install", help="Configure detected MCP clients")
    install.add_argument(
        "install_target",
        nargs="?",
        choices=("omnigent",),
        help="Compatibility alias that requires Omnigent 0.11.0 or newer",
    )
    install.set_defaults(handler=_command_install)

    search = commands.add_parser("search", help="Search local memory")
    search.add_argument("query")
    search.add_argument("-k", type=int, default=config.search_default_results)
    search.add_argument("--project", default=None, help="Optional project key to scope search")
    search.set_defaults(handler=_command_search)

    resume = commands.add_parser("resume", help="Build a bounded resume briefing for a project")
    resume.add_argument("--project", required=True, help="Explicit project key or unambiguous label")
    resume.add_argument("--query", default=None, help="Optional focus query within the project")
    resume.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    resume_actions = resume.add_mutually_exclusive_group()
    resume_actions.add_argument(
        "--continue-with",
        default=None,
        metavar="AGENT",
        help="Preview (or with --confirm, start) a new Omnigent session in another harness",
    )
    resume_actions.add_argument(
        "--reopen",
        default=None,
        metavar="SESSION_ID",
        help="Preview (or with --confirm, reopen) a compatible original Omnigent session",
    )
    resume.add_argument(
        "--workspace",
        default=None,
        help="Explicit workspace root when starting a session without an Omnigent project ID",
    )
    resume.add_argument(
        "--server",
        default=None,
        help="Explicit Omnigent server URL validated against known configuration",
    )
    resume.add_argument(
        "--confirm",
        action="store_true",
        help="Prompt for interactive confirmation after previewing and then launch once",
    )
    resume.add_argument(
        "--offline",
        action="store_true",
        help="Stay offline and return a copyable brief without probing external commands",
    )
    resume.set_defaults(handler=_command_resume)

    handoff = commands.add_parser("handoff", help="Save a guarded structured project checkpoint")
    handoff.add_argument("--project", required=True, help="Project key for the checkpoint")
    handoff.add_argument(
        "--stdin",
        action="store_true",
        required=True,
        help="Read the structured checkpoint JSON object from stdin",
    )
    handoff.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    handoff.set_defaults(handler=_command_handoff)

    check = commands.add_parser("check", help="Validate local database invariants")
    check.set_defaults(handler=_command_check)

    curate = commands.add_parser("curate", help="Run deterministic local curation")
    curate.add_argument(
        "--prune-archived-sessions-after-days",
        type=int,
        default=config.prune_archived_sessions_after_days,
        help="Delete old sessions only when every event version is archived",
    )
    curate.set_defaults(handler=_command_curate)

    backup = commands.add_parser("backup", help="Back up the local memory database")
    backup.add_argument("output", type=Path)
    backup.set_defaults(handler=_command_backup)

    restore = commands.add_parser("restore", help="Restore into a new database")
    restore.add_argument("source", type=Path)
    restore.set_defaults(handler=_command_restore)

    vacuum = commands.add_parser("vacuum", help="Vacuum and analyze local memory")
    vacuum.set_defaults(handler=_command_vacuum)

    browse = commands.add_parser("browse", help="Read the wiki in a local, read-only web view")
    browse.add_argument("--host", default="127.0.0.1")
    browse.add_argument("--port", type=int, default=8765)
    browse.set_defaults(handler=_command_browse)

    migrate = commands.add_parser(
        "migrate-postgres",
        help="Copy an existing PostgreSQL memory database into SQLite",
    )
    migrate.add_argument("--source-url", required=True)
    migrate.add_argument("destination", type=Path)
    migrate.set_defaults(handler=_command_migrate_postgres)

    importer = commands.add_parser("import", help="Import harness sessions")
    formats = importer.add_subparsers(dest="format", required=True)
    omnigent = formats.add_parser("omnigent")
    omnigent.add_argument("--db", type=Path, default=DEFAULT_OMNIGENT_DB)
    omnigent.add_argument("--user-id", required=True)
    omnigent.add_argument("--since-days", type=int, default=0)
    omnigent.add_argument("--limit", type=int, default=0)
    omnigent.set_defaults(handler=_command_import_omnigent)
    jsonl = formats.add_parser("jsonl")
    jsonl.add_argument("source", type=Path)
    jsonl.set_defaults(handler=_command_import_jsonl)
    notes = formats.add_parser("notes", help="Import meeting notes from a drop folder")
    notes.add_argument("source", type=Path)
    notes.add_argument("--user-id", required=True)
    notes.set_defaults(handler=_command_import_notes)
    server_import = formats.add_parser("omnigent-server", help="Import sessions from an Omnigent server")
    server_import.add_argument("--server", required=True)
    server_import.add_argument("--profile", required=True)
    server_import.add_argument("--user-id", required=True)
    server_import.add_argument("--since-days", type=int, default=0)
    server_import.add_argument("--limit", type=int, default=0)
    server_import.set_defaults(handler=_command_import_omnigent_server)

    sync = commands.add_parser("sync", help="Explicit remote archival")
    sync_targets = sync.add_subparsers(dest="sync_target", required=True)
    lakebase = sync_targets.add_parser("lakebase")
    lakebase.add_argument(
        "--profile",
        default=config.sync_profile,
        required=not bool(config.sync_profile),
    )
    lakebase.add_argument(
        "--project",
        default=config.sync_project,
        required=not bool(config.sync_project),
    )
    lakebase.add_argument("--branch", default=config.sync_branch)
    lakebase.add_argument("--endpoint", default=config.sync_endpoint)
    lakebase.add_argument("--database", default=config.sync_database)
    lakebase.add_argument("--limit", type=int, default=config.sync_batch_size)
    lakebase.add_argument(
        "--drain",
        action="store_true",
        help="Push consecutive batches until empty or --max-batches is reached",
    )
    lakebase.add_argument(
        "--max-batches",
        type=int,
        default=100,
        help="Maximum batches pushed by --drain (default: 100)",
    )
    lakebase.add_argument("--pull-curated", action="store_true")
    lakebase.add_argument(
        "--pull-patches",
        action="store_true",
        help="Download immutable remote curation manifests without applying them",
    )
    lakebase.add_argument(
        "--apply-patches",
        action="store_true",
        help="Download remote curation manifests and apply them with the configured policy; "
        "a conflicting group keeps the local page and a high-risk group waits for review",
    )
    lakebase.set_defaults(handler=_command_sync_lakebase)

    replica = sync_targets.add_parser("replica", help="Show the stable local replica ID")
    replica.set_defaults(handler=_command_sync_replica)

    plan = sync_targets.add_parser("plan", help="Plan a downloaded curation run locally")
    plan.add_argument("run_id", type=UUID)
    plan.add_argument(
        "--policy",
        choices=("safe", "all"),
        default=config.sync_apply_policy,
    )
    plan.set_defaults(handler=_command_sync_plan)

    apply = sync_targets.add_parser("apply", help="Apply a downloaded curation run locally")
    apply.add_argument("run_id", type=UUID)
    apply.add_argument(
        "--policy",
        choices=("safe", "all"),
        default=config.sync_apply_policy,
    )
    apply.set_defaults(handler=_command_sync_apply)

    conflicts = sync_targets.add_parser("conflicts", help="List unresolved local curation conflicts")
    conflicts.set_defaults(handler=_command_sync_conflicts)

    resolve = sync_targets.add_parser("resolve", help="Resolve one local curation conflict group")
    resolve.add_argument("run_id", type=UUID)
    resolve.add_argument("group_id", type=UUID)
    resolve.add_argument(
        "--action",
        required=True,
        choices=("keep_local", "accept_remote", "merged", "defer"),
    )
    resolve.set_defaults(handler=_command_sync_resolve)
    return parser


def _command_init(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import initialize_database

    initialize_database(_target(args))
    print("WikiBricks local schema is ready.")
    return 0


def _command_install(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import initialize_database
    from wikibricks.omnigent_install import install_integrations, install_omnigent

    initialize_database(_target(args))
    result = (
        install_omnigent()
        if args.install_target == "omnigent"
        else install_integrations()
    )
    _print_json(result)
    return 0


def _command_search(args: argparse.Namespace) -> int:
    store = _store(_target(args))
    store.migrate()
    _print_json(store.search(args.query, num_results=args.k, project=args.project))
    return 0


def _command_resume(args: argparse.Namespace) -> int:
    from wikibricks.continuation import (
        execute_continuation,
        interactive_confirm,
        preview_continue_with,
        preview_reopen_session,
        render_continuation_preview,
    )
    from wikibricks.continuity import build_resume_briefing

    continue_with = getattr(args, "continue_with", None)
    reopen = getattr(args, "reopen", None)
    confirm = bool(getattr(args, "confirm", False))
    offline = bool(getattr(args, "offline", False))

    if confirm and not (continue_with or reopen):
        print("--confirm requires --continue-with AGENT or --reopen SESSION_ID", file=sys.stderr)
        return 2
    if confirm and args.as_json:
        print("--confirm cannot be combined with --json; JSON mode never launches sessions", file=sys.stderr)
        return 2

    store = _store(_target(args))
    store.migrate()

    if not continue_with and not reopen:
        briefing = build_resume_briefing(
            store,
            project=args.project,
            query=args.query,
        )
        if args.as_json:
            _print_json(briefing)
        else:
            print(briefing["briefing"])
        return 1 if briefing["status"] == "ambiguous" else 0

    if continue_with:
        preview = preview_continue_with(
            store,
            project=args.project,
            agent=continue_with,
            query=args.query,
            workspace=getattr(args, "workspace", None),
            server=getattr(args, "server", None),
            offline=offline,
        )
    else:
        preview = preview_reopen_session(
            store,
            project=args.project,
            session_id=reopen,
            query=args.query,
            server=getattr(args, "server", None),
            offline=offline,
        )

    if args.as_json:
        _print_json(preview)
        return 1 if preview["status"] == "ambiguous" else 0

    print(render_continuation_preview(preview))
    if not confirm:
        if preview["can_launch"]:
            print("\nPreview only (nothing sent). Re-run with --confirm to launch interactively.")
        return 1 if preview["status"] == "ambiguous" else 0

    if not preview["can_launch"]:
        print(
            f"\nCannot launch ({preview.get('reason')}): {preview.get('message')}",
            file=sys.stderr,
        )
        return 1

    if not interactive_confirm():
        print("Canceled. Nothing was sent.")
        return 1

    outcome = execute_continuation(preview)
    print(f"\nLaunch status: {outcome['status']}: {outcome['message']}")
    return 0 if outcome["launched"] else 1


def _command_handoff(args: argparse.Namespace) -> int:
    from wikibricks.client import WikiClient
    from wikibricks.continuity import VersionConflictError, save_handoff
    from wikibricks.projects import AmbiguousProjectError

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"Invalid handoff JSON: {exc}", file=sys.stderr)
        return 2

    client = WikiClient(_target(args))
    try:
        result = save_handoff(
            client,
            project=args.project,
            payload=payload,
            created_by="cli",
        )
    except (VersionConflictError, AmbiguousProjectError) as exc:
        if args.as_json:
            _print_json({"status": "conflict", "error": str(exc)})
        else:
            print(str(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.as_json:
        _print_json(result)
    else:
        print(
            f"Saved checkpoint {result['path']} (version {result['version']}, "
            f"status: {result['status']}). {result['sync_note']}"
        )
    return 0


def _command_check(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import check_database

    result = check_database(_target(args))
    _print_json(result)
    return 0 if result["ok"] else 1


def _command_curate(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import curate_database

    result = curate_database(
        _target(args),
        prune_archived_sessions_after_days=args.prune_archived_sessions_after_days,
    )
    _print_json(result)
    return 0


def _command_backup(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import backup_database

    backup_database(_target(args), args.output)
    print(args.output)
    return 0


def _command_restore(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import restore_database

    restore_database(args.source, _target(args))
    print("WikiBricks backup restored and ready.")
    return 0


def _command_vacuum(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import vacuum_database

    vacuum_database(_target(args))
    print("WikiBricks vacuum complete.")
    return 0


def _command_browse(args: argparse.Namespace) -> int:
    if args.database_url:
        raise SystemExit("wikibricks browse reads the local SQLite store, not --database-url")
    from wikibricks.browse import serve

    serve(args.database_path, host=args.host, port=args.port)
    return 0


def _command_migrate_postgres(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from wikibricks.migrate_postgres import migrate_postgres

    _print_json(asdict(migrate_postgres(args.source_url, args.destination)))
    return 0


def _command_import_omnigent(args: argparse.Namespace) -> int:
    result = import_omnigent(
        database_url=_target(args),
        db_path=args.db,
        user_id=args.user_id,
        since_days=args.since_days,
        limit=args.limit,
    )
    _print_json(result)
    return 1 if result["errors"] else 0


def _command_import_jsonl(args: argparse.Namespace) -> int:
    result = import_jsonl(database_url=_target(args), source=args.source)
    _print_json(result)
    return 1 if result["errors"] else 0


def _command_import_notes(args: argparse.Namespace) -> int:
    result = import_notes(
        database_url=_target(args),
        source=args.source,
        user_id=args.user_id,
    )
    _print_json(result)
    return 1 if result["errors"] else 0


def _command_import_omnigent_server(args: argparse.Namespace) -> int:
    result = import_omnigent_server(
        database_url=_target(args),
        server=args.server,
        profile=args.profile,
        user_id=args.user_id,
        since_days=args.since_days,
        limit=args.limit,
    )
    _print_json(result)
    return 1 if result["errors"] else 0


def _command_sync_lakebase(args: argparse.Namespace) -> int:
    from wikibricks.remote.lakebase import (
        LakebaseTarget,
        pull_curated_snapshot,
        pull_curation_patches,
        sync_to_archive,
    )

    local = _store(_target(args))
    local.migrate()
    target = LakebaseTarget(
        project=args.project,
        branch=args.branch,
        endpoint=args.endpoint,
        database=args.database,
        profile=args.profile,
    )
    remote_url = target.fresh_database_url()
    result = sync_to_archive(
        local,
        remote_url,
        limit=args.limit,
        drain=args.drain,
        max_batches=args.max_batches,
    )
    if args.pull_curated:
        remote_url = target.fresh_database_url()
        result["curated_pages_imported"] = pull_curated_snapshot(local, remote_url)
    if args.pull_patches or args.apply_patches:
        remote_url = target.fresh_database_url()
        result["curation"] = pull_curation_patches(local, remote_url)
    if args.apply_patches:
        from wikibricks.automation import apply_pending_runs
        from wikibricks.config import load_config

        applied = apply_pending_runs(local, policy=load_config().sync_apply_policy)
        result["applied"] = {
            "runs": [
                {"run_id": item["run_id"], "counts": item["counts"]}
                for item in applied["applications"]
            ],
            "kept_local_runs": applied["kept_local_runs"],
        }
    _print_json(result)
    return 0


def _command_sync_replica(args: argparse.Namespace) -> int:
    from wikibricks.curation_sync import get_or_create_replica_id

    store = _store(_target(args))
    _print_json({"replica_id": str(get_or_create_replica_id(store))})
    return 0


def _command_sync_plan(args: argparse.Namespace) -> int:
    from wikibricks.curation_sync import plan_run

    store = _store(_target(args))
    _print_json(plan_run(store, args.run_id, policy=args.policy))
    return 0


def _command_sync_apply(args: argparse.Namespace) -> int:
    from wikibricks.curation_sync import apply_run

    store = _store(_target(args))
    _print_json(apply_run(store, args.run_id, policy=args.policy))
    return 0


def _command_sync_conflicts(args: argparse.Namespace) -> int:
    from wikibricks.curation_sync import list_conflicts

    store = _store(_target(args))
    _print_json(list_conflicts(store))
    return 0


def _command_sync_resolve(args: argparse.Namespace) -> int:
    from wikibricks.curation_sync import resolve_conflict

    store = _store(_target(args))
    _print_json(
        resolve_conflict(
            store,
            args.run_id,
            args.group_id,
            action=args.action,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    from wikibricks.config import load_config

    args = build_parser(load_config()).parse_args(argv)
    return int(args.handler(args))


def init_main() -> int:
    return main([*sys.argv[1:], "init"])


if __name__ == "__main__":
    raise SystemExit(main())
