"""Pure local/remote storage target classification."""

from pathlib import Path

POSTGRES_NOT_LOCAL = (
    "The local WikiBricks store is SQLite; PostgreSQL is supported only as the Lakebase archive. "
    "Copy an existing PostgreSQL store with 'wikibricks migrate-postgres --source-url URL "
    "~/.wikibricks/wikibricks.db', then remove database.url from config.yml and unset "
    "WIKIBRICKS_DATABASE_URL."
)


def is_postgres_target(target: str | Path | None) -> bool:
    return isinstance(target, str) and (
        target.startswith(("postgresql://", "postgres://"))
        or ("dbname=" in target and ("host=" in target or "user=" in target))
    )


__all__ = ["POSTGRES_NOT_LOCAL", "is_postgres_target"]
