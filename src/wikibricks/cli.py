"""Command-line interface for local WikiBricks and explicit remote sync."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from wikibricks.adapters.jsonl import iter_jsonl_sessions
from wikibricks.adapters.meeting_notes import iter_note_files, note_to_session
from wikibricks.adapters.omnigent_export import export_to_session
from wikibricks.omnigent_server import export_session, list_project_names, list_sessions, resolve_token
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
    from wikibricks.capture import import_local_omnigent_db

    store = _store(database_url)
    store.migrate()
    outcome = import_local_omnigent_db(
        store,
        db_path=db_path,
        user_id=user_id,
        since_days=since_days,
        limit=limit,
        use_lease=True,
    )
    if outcome.get("status") == "busy":
        raise RuntimeError("Local Omnigent capture is currently busy in another worker")
    return {
        "scanned": int(outcome["scanned"]),
        "imported": int(outcome["imported"]),
        "skipped": int(outcome["skipped"]),
        "errors": int(outcome["errors"]),
    }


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
    from wikibricks.capture import import_omnigent_server_manual

    store = _store(database_url)
    store.migrate()
    return import_omnigent_server_manual(
        store,
        server=server,
        profile=profile,
        user_id=user_id,
        since_days=since_days,
        limit=limit,
        list_fn=list_sessions,
        export_fn=export_session,
        token_fn=resolve_token,
        convert_fn=export_to_session,
        project_names_fn=list_project_names,
    )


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

    doctor = commands.add_parser(
        "doctor",
        help="Run a read-only, offline health check across database, clients, capture, sync, and review",
    )
    doctor.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    doctor.set_defaults(handler=_command_doctor)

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

    review = sync_targets.add_parser(
        "review",
        help="Preview or safely decide one curation patch group",
    )
    review.add_argument("run_id", type=UUID)
    review.add_argument("group_id", type=UUID)
    review.add_argument(
        "--action",
        choices=("approve", "keep-local", "defer"),
        default=None,
        help="Single-group decision (omit for read-only preview)",
    )
    review.add_argument(
        "--preview-id",
        default=None,
        help="Deterministic preview ID from preview output (required with --action)",
    )
    review.add_argument("--json", action="store_true", dest="as_json")
    review.set_defaults(handler=_command_sync_review)
    return parser


def _command_init(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import initialize_database

    initialize_database(_target(args))
    print("WikiBricks local schema is ready.")
    return 0


_RESTART_NOTE = (
    "Running WikiBricks MCP servers keep the old version until their client "
    "restarts or reconnects them."
)


def _command_install(args: argparse.Namespace) -> int:
    from wikibricks.maintenance import initialize_database
    from wikibricks.omnigent_install import install_integrations, install_omnigent

    initialize_database(_target(args))
    result = (
        install_omnigent()
        if args.install_target == "omnigent"
        else install_integrations()
    )
    _print_json({**result, "restart_note": _RESTART_NOTE})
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


def _command_doctor(args: argparse.Namespace) -> int:
    from wikibricks.doctor import build_doctor_report, render_doctor_text

    report = build_doctor_report(_target(args))
    if args.as_json:
        _print_json(report)
    else:
        print(render_doctor_text(report))
    return int(report["exit_code"])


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
    from wikibricks.automation import record_remote_sync
    from wikibricks.config import load_config

    local = _store(_target(args))
    local.migrate()
    config = load_config()
    with record_remote_sync(local, max_backoff_seconds=config.sync_interval_hours * 3600):
        result = _sync_lakebase(local, args, apply_policy=config.sync_apply_policy)
    _print_json(result)
    return 0


def _sync_lakebase(local: Any, args: argparse.Namespace, *, apply_policy: str) -> dict[str, Any]:
    from wikibricks.remote.lakebase import (
        LakebaseTarget,
        pull_curated_snapshot,
        pull_curation_patches,
        sync_to_archive,
    )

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

        applied = apply_pending_runs(local, policy=apply_policy)
        result["applied"] = {
            "runs": [
                {"run_id": item["run_id"], "counts": item["counts"]}
                for item in applied["applications"]
            ],
            "kept_local_runs": applied["kept_local_runs"],
        }
    return result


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


def _command_sync_review(args: argparse.Namespace) -> int:
    from wikibricks.continuation import interactive_confirm
    from wikibricks.curation_sync import (
        ReviewPreviewError,
        preview_group,
        render_group_preview_text,
        review_group,
    )

    if args.action is not None and not (args.preview_id and str(args.preview_id).strip()):
        print("--preview-id is required when --action is specified", file=sys.stderr)
        return 2
    if args.action is None and args.preview_id:
        print("--preview-id requires --action approve|keep-local|defer", file=sys.stderr)
        return 2

    store = _store(_target(args))
    try:
        if args.action is None:
            preview = preview_group(store, args.run_id, args.group_id)
            if args.as_json:
                _print_json(preview)
            else:
                print(render_group_preview_text(preview))
            return 0

        if args.action == "defer":
            result = review_group(
                store,
                args.run_id,
                args.group_id,
                action="defer",
                preview_id=args.preview_id,
            )
            if args.as_json:
                _print_json(result)
            else:
                print(f"Deferred group {args.group_id} (no changes written).")
            return 0

        # Mutating decision (approve or keep-local): verify preview first, then require interactive confirmation.
        preview = preview_group(store, args.run_id, args.group_id)
        if preview["state"] != "already_processed" and args.preview_id != preview["preview_id"]:
            print(
                "Error (preview_changed): preview_id does not match current local state; "
                f"re-run `wikibricks sync review {args.run_id} {args.group_id}` first.",
                file=sys.stderr,
            )
            return 1

        prompt = (
            f"Confirm {args.action} for run {args.run_id} group {args.group_id} "
            f"(preview {args.preview_id})? [y/N]: "
        )
        if not interactive_confirm(prompt):
            print("Canceled. No changes written.", file=sys.stderr)
            return 1

        result = review_group(
            store,
            args.run_id,
            args.group_id,
            action=args.action,
            preview_id=args.preview_id,
        )
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except ReviewPreviewError as exc:
        print(f"Error ({exc.code}): {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        _print_json(result)
    else:
        suffix = " (already processed; no duplicate writes)" if result.get("replayed") else ""
        print(f"Group {args.group_id}: {result['status']}{suffix}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from wikibricks.config import load_config

    args = build_parser(load_config()).parse_args(argv)
    return int(args.handler(args))


def init_main() -> int:
    return main([*sys.argv[1:], "init"])


if __name__ == "__main__":
    raise SystemExit(main())
