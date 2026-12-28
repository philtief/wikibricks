"""What was worked on, and when: the data behind the browser's Today, Projects, and Timeline pages."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from wikibricks.projects import session_project_map

# A scheduler puts its start time behind the title: "nightly-triage (2026-12-28 11:08)".
_RUN_TIME = re.compile(r"\s*\(?\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?\)?\s*$")
_CONTROL = re.compile(r"\x1b?\[20[01]~|[\x00-\x08\x0b-\x1f\x7f]")
_MAX_USER_MESSAGES = 6


@dataclass
class Work:
    """One piece of work: every session of a project that carries the same title."""

    title: str
    path: str
    session_id: str
    project: str | None
    label: str | None
    kind: str
    at: datetime
    imported: bool
    runs: int = 1
    scheduled: bool = False


def sessions_as_work(conn: sqlite3.Connection, *, catalog: Any = None) -> list[Work]:
    """Return every session, newest first, with its project and its local time."""
    projects = session_project_map(conn, catalog=catalog)
    found = []
    for session_id, harness, path, title, at, imported in conn.execute(
        "SELECT session_id, harness, page_path, title, coalesce(source_updated_at, started_at, updated_at), "
        "source_updated_at IS NULL AND started_at IS NULL FROM sessions"
    ):
        try:
            when = datetime.fromisoformat(str(at).replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        project = projects.get(session_id)
        filed = project is not None and project.resolved
        name = _RUN_TIME.sub("", title or "")
        readable = _CONTROL.sub("", name).strip(" …")
        found.append(
            Work(
                title=name if readable else f"Untitled session {session_id[:8]}",
                path=path,
                session_id=session_id,
                project=project.project_key if filed else None,
                label=(project.label or project.project_key) if filed else None,
                kind="meeting" if harness == "meeting-notes" else "session",
                at=when,
                imported=bool(imported),
                scheduled=name != (title or ""),
            )
        )
    return sorted(found, key=lambda work: (work.at, work.session_id), reverse=True)


def distinct(sessions: Iterable[Work]) -> list[Work]:
    """Join sessions of one project that share a title, so a nightly job counts once."""
    joined: dict[tuple[str | None, str], Work] = {}
    for work in sessions:
        key = (work.project, work.title)
        if key in joined:
            joined[key].runs += 1
        else:
            joined[key] = Work(**vars(work))
    return list(joined.values())


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def count_by(sessions: Iterable[Work], start: Any) -> dict[date, int]:
    """Count the distinct pieces of work for each period that `start` returns for a day."""
    titles: dict[date, set[tuple[str | None, str]]] = defaultdict(set)
    for work in sessions:
        titles[start(work.at.date())].add((work.project, work.title))
    return {period: len(found) for period, found in titles.items()}


def last_question(conn: sqlite3.Connection, session_id: str) -> str:
    """Return the last message a person wrote in a session, without what a harness added."""
    for (content,) in conn.execute(
        "SELECT v.content FROM session_events e JOIN session_event_versions v ON v.version_id = e.current_version_id "
        "WHERE e.session_id = ? AND e.active = 1 AND v.kind = 'user' ORDER BY e.position DESC LIMIT ?",
        (session_id, _MAX_USER_MESSAGES),
    ):
        text = " ".join(_CONTROL.sub(" ", content).split())
        if len(text) > 3 and not text.startswith("<"):
            return text
    return ""


def filed_under(conn: sqlite3.Connection, session_id: str) -> tuple[str, str] | None:
    """Return the path and title of the wiki page a session belongs to."""
    row = conn.execute(
        "SELECT p.path, v.title FROM session_topics t JOIN pages p ON p.path = t.page_path AND p.status = 'active' "
        "JOIN page_versions v ON v.version_id = p.current_version_id WHERE t.session_id = ?",
        (session_id,),
    ).fetchone()
    return (row[0], row[1]) if row else None


def pages_changed(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Return the pages written in a period, newest first, with the typed links they gained."""
    window = (since.astimezone().timestamp(), until.astimezone().timestamp())
    linked = defaultdict(list)
    for source, target, title in conn.execute(
        "SELECT l.source_page_id, p.path, v.title FROM links l JOIN pages p ON p.page_id = l.target_page_id "
        "JOIN page_versions v ON v.version_id = p.current_version_id "
        "WHERE l.link_type != 'mentions' AND p.status = 'active' AND unixepoch(l.created_at) >= ? "
        "AND unixepoch(l.created_at) < ? ORDER BY l.created_at DESC, p.path",
        window,
    ):
        if (target, title) not in linked[source]:
            linked[source].append((target, title))
    return [
        {
            "path": path,
            "title": title,
            "summary": str(json.loads(content).get("summary") or ""),
            "at": datetime.fromisoformat(str(at).replace("Z", "+00:00")).astimezone(),
            "new": first == 1,
            "links": linked[page_id],
        }
        for page_id, path, title, content, at, first in conn.execute(
            "SELECT p.page_id, p.path, v.title, v.content, changed.at, changed.first FROM pages p "
            "JOIN (SELECT page_id, max(created_at) AS at, min(version) AS first FROM page_versions "
            "WHERE unixepoch(created_at) >= ? AND unixepoch(created_at) < ? GROUP BY page_id) changed "
            "ON changed.page_id = p.page_id JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive') ORDER BY changed.at DESC, p.path",
            window,
        )
    ]
