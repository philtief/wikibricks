"""Command-line entry point for the optional local curator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from wikibricks_curator.gateway import chat_json, resolve_token


def build_parser() -> argparse.ArgumentParser:
    from wikibricks.config import load_config

    config = load_config()
    parser = argparse.ArgumentParser(prog="wikibricks-curator")
    commands = parser.add_subparsers(dest="command", required=True)
    propose = commands.add_parser("propose", help="Propose local curation updates")
    digest = commands.add_parser(
        "digest", help="Give pages a short summary and key points, keeping the body"
    )
    merge = commands.add_parser(
        "merge", help="Merge suggestions that no longer fit their page into the current text"
    )
    for command in (propose, digest, merge):
        command.add_argument("--database-path", type=Path, default=config.database_path)
        command.add_argument("--base-url", required=True)
        command.add_argument("--profile", default=config.sync_profile)
        command.add_argument("--model", default="system.ai.glm-5-3-flash")
        command.add_argument("--dry-run", action="store_true")
    digest.add_argument("--limit", type=int, default=10)
    merge.add_argument("--limit", type=int, default=25, help="how many pages to merge at most")
    merge.add_argument("--since-days", type=int, default=7, help="how far back to look for suggestions")
    propose.add_argument("--projects", type=int, default=3)
    propose.add_argument(
        "--since-days",
        type=int,
        default=7,
        help="how far back to look for sessions that still need routing",
    )
    propose.add_argument("--no-apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from wikibricks_curator.curator import run_curator

    token = resolve_token(args.profile)

    def chat(system_prompt: str, request: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
        return chat_json(
            system_prompt,
            request,
            schema,
            base_url=args.base_url,
            token=token,
            model=args.model,
        )

    if args.command == "merge":
        from wikibricks_curator.merge import run_merge

        result = run_merge(
            args.database_path, chat=chat, limit=args.limit, since_days=args.since_days, dry_run=args.dry_run
        )
        print(json.dumps(result, default=str, indent=2))
        return 1 if result["pages"] and result["errors"] == len(result["pages"]) else 0

    if args.command == "digest":
        from wikibricks_curator.digest import run_digest

        result = run_digest(args.database_path, chat=chat, limit=args.limit, dry_run=args.dry_run)
        print(json.dumps(result, default=str, indent=2))
        # One page the model keeps getting wrong waits for the next run.
        return 1 if result["pages"] and result["errors"] == len(result["pages"]) else 0

    result = run_curator(
        args.database_path,
        chat=chat,
        projects=args.projects,
        apply=not args.no_apply,
        dry_run=args.dry_run,
        since_days=args.since_days,
    )
    print(json.dumps(result, default=str, indent=2))
    return 1 if result["errors"] else 0
