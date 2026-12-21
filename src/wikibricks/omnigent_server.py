"""Bounded Omnigent server access using only the Python standard library."""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class ListSessionsPageResult:
    """Bounded result from listing Omnigent server sessions."""

    sessions: list[dict[str, Any]]
    pages_fetched: int
    has_more: bool
    next_after: str | None
    truncated: bool
    ordering: Literal["descending", "ascending", "unknown"]
    expired_continuation: bool = False


def _open_request(
    opener: Callable[..., Any],
    request: urllib.request.Request,
    *,
    timeout_seconds: int,
) -> Any:
    try:
        sig = inspect.signature(opener)
        params = sig.parameters
        if "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return opener(request, timeout=timeout_seconds)
    except (TypeError, ValueError):
        pass
    return opener(request)


def _int_updated_at(item: dict[str, Any]) -> int | None:
    raw = item.get("updated_at")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _detect_ordering(sessions: list[dict[str, Any]]) -> Literal["descending", "ascending", "unknown"]:
    timestamps = [ts for item in sessions if (ts := _int_updated_at(item)) is not None]
    if len(timestamps) < 2 or len(set(timestamps)) < 2:
        return "unknown"
    non_increasing = all(timestamps[idx] >= timestamps[idx + 1] for idx in range(len(timestamps) - 1))
    non_decreasing = all(timestamps[idx] <= timestamps[idx + 1] for idx in range(len(timestamps) - 1))
    if non_increasing and not non_decreasing:
        return "descending"
    if non_decreasing and not non_increasing:
        return "ascending"
    return "unknown"


def list_sessions_bounded(
    server: str,
    token: str,
    *,
    start_after: str | None = None,
    max_pages: int = 5,
    limit: int = 100,
    timeout_seconds: int = 15,
    deadline_monotonic: float | None = None,
    early_cutoff_updated_at: int | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> ListSessionsPageResult:
    """List up to max_pages of sessions, returning continuation state if more exist."""
    sessions: list[dict[str, Any]] = []
    after = start_after
    pages_fetched = 0
    has_more = False
    truncated = False
    used_start_after = start_after is not None

    for _ in range(max(1, max_pages)):
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            truncated = True
            has_more = True
            break
        parameters: dict[str, str] = {"limit": str(limit)}
        if after is not None:
            parameters["after"] = after
        request = urllib.request.Request(
            f"{server.rstrip('/')}/v1/sessions?{urllib.parse.urlencode(parameters)}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with _open_request(opener, request, timeout_seconds=timeout_seconds) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            if used_start_after and pages_fetched == 0 and exc.code in (400, 404, 410):
                return ListSessionsPageResult(
                    sessions=[],
                    pages_fetched=0,
                    has_more=False,
                    next_after=None,
                    truncated=False,
                    ordering="unknown",
                    expired_continuation=True,
                )
            raise

        pages_fetched += 1
        page_items = [item for item in payload.get("data", []) if isinstance(item, dict)]
        sessions.extend(page_items)
        has_more = bool(payload.get("has_more"))
        last_id = payload.get("last_id")
        if not has_more:
            after = None
            break
        if not last_id or str(last_id) == after:
            has_more = False
            after = None
            break
        after = str(last_id)

        # Verify strict descending ordering across all fetched items before taking an early cutoff.
        if early_cutoff_updated_at is not None and page_items:
            ordering_now = _detect_ordering(sessions)
            last_ts = _int_updated_at(page_items[-1])
            if (
                ordering_now == "descending"
                and last_ts is not None
                and last_ts < early_cutoff_updated_at
            ):
                has_more = False
                after = None
                break
    else:
        if has_more:
            truncated = True

    return ListSessionsPageResult(
        sessions=sessions,
        pages_fetched=pages_fetched,
        has_more=has_more,
        next_after=after if has_more else None,
        truncated=truncated,
        ordering=_detect_ordering(sessions),
        expired_continuation=False,
    )


def list_sessions(
    server: str,
    token: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout_seconds: int = 15,
) -> list[dict[str, Any]]:
    """List all accessible sessions, following the server's opaque cursor."""
    result = list_sessions_bounded(
        server,
        token,
        max_pages=1000,
        timeout_seconds=timeout_seconds,
        opener=opener,
    )
    return result.sessions


def list_project_names(
    server: str,
    token: str,
    *,
    max_pages: int = 5,
    limit: int = 100,
    timeout_seconds: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, str]:
    """Return ``{project_id: name}`` from at most ``max_pages`` pages of ``GET /v1/projects``."""
    names: dict[str, str] = {}
    after: str | None = None
    for _ in range(max(1, max_pages)):
        parameters: dict[str, str] = {"limit": str(limit)}
        if after is not None:
            parameters["after"] = after
        request = urllib.request.Request(
            f"{server.rstrip('/')}/v1/projects?{urllib.parse.urlencode(parameters)}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with _open_request(opener, request, timeout_seconds=timeout_seconds) as response:
            payload = json.load(response)
        for item in payload.get("data", []):
            if not isinstance(item, dict):
                continue
            project_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if project_id and name:
                names[project_id] = name
        last_id = payload.get("last_id")
        if not payload.get("has_more") or not last_id or str(last_id) == after:
            break
        after = str(last_id)
    return names


def export_session(
    server: str,
    session_id: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
    timeout_seconds: int = 60,
) -> list[str]:
    """Run the Omnigent CLI export and return its JSONL lines."""
    with tempfile.NamedTemporaryFile(prefix="wikibricks-omnigent-", suffix=".jsonl") as handle:
        output = Path(handle.name)
        result = runner(
            [
                "omnigent",
                "session",
                "export",
                "--id",
                session_id,
                "--server",
                server,
                "-o",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        if result is None:
            raise RuntimeError("omnigent session export returned no result")
        return output.read_text(encoding="utf-8").splitlines()


def resolve_token(profile: str, *, timeout_seconds: int = 15) -> str:
    """Resolve the explicit token from the environment or the Databricks CLI."""
    token = os.environ.get("WIKIBRICKS_OMNIGENT_TOKEN")
    if token:
        return token
    result = subprocess.run(
        ["databricks", "auth", "token", "--profile", profile],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    payload = json.loads(result.stdout)
    token = payload.get("access_token")
    if not token:
        raise ValueError("Databricks auth token response did not contain access_token")
    return str(token)


__all__ = [
    "ListSessionsPageResult",
    "export_session",
    "list_project_names",
    "list_sessions",
    "list_sessions_bounded",
    "resolve_token",
]
