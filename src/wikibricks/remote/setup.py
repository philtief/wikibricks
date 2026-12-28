"""Set up the Lakebase archive and the weekly Databricks job with one command."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import sys
import zipfile
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

import yaml

from wikibricks.install_io import write_text_atomic
from wikibricks.remote.lakebase import LakebaseTarget

JOB_NAME = "WikiBricks weekly remote maintenance"
# The repository's bundle prefixes the name with its target; adopt that job instead of adding a second.
_JOB_NAMES = (JOB_NAME, f"[personal] {JOB_NAME}")
_JOB_TIMEOUT_SECONDS = 5400


def build_wheel() -> tuple[str, bytes]:
    """Pack the installed packages, so the job runs the same version as this machine."""
    dist = distribution("wikibricks")
    root = Path(__file__).resolve().parents[2]
    info = f"wikibricks-{dist.version}.dist-info"
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for package in ("wikibricks", "wikibricks_remote")
        for path in sorted((root / package).rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }
    files[f"{info}/METADATA"] = (dist.read_text("METADATA") or "").encode()
    files[f"{info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: wikibricks\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    files[f"{info}/entry_points.txt"] = (
        b"[console_scripts]\nwikibricks-remote-maintenance = wikibricks_remote.main:main\n"
    )
    record = "".join(
        f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}\n"
        for name, data in files.items()
    )
    files[f"{info}/RECORD"] = f"{record}{info}/RECORD,,\n".encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return f"wikibricks-{dist.version}-py3-none-any.whl", buffer.getvalue()


def job_settings(
    target: LakebaseTarget, *, wheel: str, user: str, model_endpoint: str, embedding_endpoint: str
) -> dict[str, Any]:
    """Return the weekly job, equal to resources/wikibricks_remote.job.yml with an active schedule."""
    return {
        "name": JOB_NAME,
        "description": "Publish reviewable curation manifests from the optional Lakebase archive.",
        "max_concurrent_runs": 1,
        "timeout_seconds": _JOB_TIMEOUT_SECONDS,
        "email_notifications": {"on_failure": [user]},
        "schedule": {
            "quartz_cron_expression": "0 0 4 ? * SUN",
            "timezone_id": "UTC",
            "pause_status": "UNPAUSED",
        },
        "tasks": [
            {
                "task_key": "maintain",
                "environment_key": "remote",
                "timeout_seconds": _JOB_TIMEOUT_SECONDS,
                "max_retries": 1,
                "min_retry_interval_millis": 60000,
                "retry_on_timeout": False,
                "python_wheel_task": {
                    "package_name": "wikibricks",
                    "entry_point": "wikibricks-remote-maintenance",
                    "named_parameters": {
                        "project": target.project,
                        "branch": target.branch,
                        "endpoint": target.endpoint,
                        "database": target.database,
                        "model-endpoint": model_endpoint,
                        "embedding-endpoint": embedding_endpoint,
                    },
                },
            }
        ],
        "environments": [
            {
                "environment_key": "remote",
                "spec": {
                    "client": "4",
                    "dependencies": [wheel, "databricks-sdk>=0.85.0", "psycopg[binary]==3.2.13"],
                },
            }
        ],
    }


def update_sync_config(path: Path, values: dict[str, Any]) -> bool:
    """Set keys in the sync block of config.yml and keep every other line and comment."""
    text = path.read_text(encoding="utf-8") if path.exists() else "version: 1\n"
    current = (yaml.safe_load(text) or {}).get("sync") or {}
    changes = {key: value for key, value in values.items() if current.get(key) != value}
    if not changes:
        return False
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith("sync:")), None)
    if start is None:
        lines.append("sync:")
        start = len(lines) - 1
    end = next(
        (index for index in range(start + 1, len(lines)) if re.match(r"[^\s#]", lines[index])), len(lines)
    )
    for key, value in changes.items():
        line = f"  {key}: {value}"
        found = next((i for i in range(start + 1, end) if re.match(rf"\s+{key}:", lines[i])), None)
        if found is None:
            lines.insert(start + 1, line)
            end += 1
        else:
            lines[found] = line
    updated = "\n".join(lines) + "\n"
    try:
        applied = yaml.safe_load(updated)["sync"] == {**current, **values}
    except yaml.YAMLError:
        applied = False
    if not applied:
        wanted = ", ".join(f"{key}: {value}" for key, value in values.items())
        raise RuntimeError(f"Cannot update {path}; set these keys under sync yourself: {wanted}")
    write_text_atomic(path, updated)
    return True


def _ensure_project(workspace: Any, project: str) -> bool:
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.postgres import Project, ProjectDefaultEndpointSettings, ProjectSpec
    from google.protobuf.duration_pb2 import Duration

    try:
        workspace.postgres.get_project(f"projects/{project}")
        return False
    except NotFound:
        pass
    settings = ProjectDefaultEndpointSettings(
        autoscaling_limit_min_cu=0.5,
        autoscaling_limit_max_cu=2,
        suspend_timeout_duration=Duration(seconds=300),
    )
    spec = ProjectSpec(display_name=project, default_endpoint_settings=settings)
    workspace.postgres.create_project(Project(spec=spec), project).wait()
    return True


def _ensure_database(maintenance_url: str, database: str) -> bool:
    import psycopg
    from psycopg import sql

    with psycopg.connect(maintenance_url, autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone():
            return False
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    return True


def find_job(workspace: Any) -> Any | None:
    """Return the weekly job this user owns, whether setup or the bundle created it."""
    user = workspace.current_user.me().user_name
    for name in _JOB_NAMES:
        for job in workspace.jobs.list(name=name):
            if job.creator_user_name == user:
                return job
    return None


def _deploy_job(workspace: Any, target: LakebaseTarget, *, model_endpoint: str, embedding_endpoint: str) -> int:
    from databricks.sdk.service.jobs import JobSettings
    from databricks.sdk.service.workspace import ImportFormat

    user = workspace.current_user.me().user_name
    name, content = build_wheel()
    folder = f"/Workspace/Users/{user}/.wikibricks"
    workspace.workspace.mkdirs(folder)
    workspace.workspace.upload(f"{folder}/{name}", content, format=ImportFormat.AUTO, overwrite=True)
    settings = JobSettings.from_dict(
        job_settings(
            target,
            wheel=f"{folder}/{name}",
            user=user,
            model_endpoint=model_endpoint,
            embedding_endpoint=embedding_endpoint,
        )
    )
    job = find_job(workspace)
    if job is not None:
        settings.name = job.settings.name
        workspace.jobs.reset(job.job_id, settings)
        return job.job_id
    return workspace.jobs.create(
        **{field: getattr(settings, field) for field in settings.__dataclass_fields__ if getattr(settings, field)}
    ).job_id


def setup_lakebase(
    target: LakebaseTarget,
    *,
    config_path: Path,
    model_endpoint: str,
    embedding_endpoint: str,
    workspace: Any = None,
) -> dict[str, Any]:
    """Create what is missing and update the rest; running it again is safe."""
    if workspace is None:
        from databricks.sdk import WorkspaceClient

        workspace = WorkspaceClient(profile=target.profile)

    def step(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    step("Checking the model endpoints")
    for endpoint in (model_endpoint, embedding_endpoint):
        workspace.serving_endpoints.get(endpoint)  # A missing model would fail the job on Sunday.
    step(f"Checking the Lakebase project {target.project}")
    created_project = _ensure_project(workspace, target.project)
    maintenance = LakebaseTarget(target.project, target.branch, target.endpoint, "databricks_postgres", target.profile)
    created_database = _ensure_database(maintenance.fresh_database_url(), target.database)
    step("Deploying the weekly job")
    job_id = _deploy_job(workspace, target, model_endpoint=model_endpoint, embedding_endpoint=embedding_endpoint)
    values = {
        "profile": target.profile,
        "project": target.project,
        "branch": target.branch,
        "endpoint": target.endpoint,
        "database": target.database,
        "workspace_url": workspace.config.host,
        "job_id": job_id,
    }
    return {
        "project": {"id": target.project, "created": created_project},
        "database": {"name": target.database, "created": created_database},
        "job": {"id": job_id, "url": f"{workspace.config.host}/jobs/{job_id}", "schedule": "Sunday 04:00 UTC"},
        "config": {"path": str(config_path), "updated": update_sync_config(config_path, values)},
    }
