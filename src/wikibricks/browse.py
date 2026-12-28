"""A local, read-only web view of the wiki: map, Today, projects, timeline, review, health, and pages."""

from __future__ import annotations

import json
import math
import re
import shlex
import sqlite3
from datetime import date, datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from wikibricks.activity import (
    Work,
    count_by,
    distinct,
    filed_under,
    last_question,
    monday,
    pages_changed,
    sessions_as_work,
)
from wikibricks.config import WikiBricksConfig, load_config
from wikibricks.curation.digest import undigested_pages
from wikibricks.curation.planning import list_pending_group_previews
from wikibricks.doctor import build_doctor_report
from wikibricks.map_data import map_data, short_title
from wikibricks.projects import build_project_catalog
from wikibricks.remote.status import remote_job_status
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks.web_queries import (
    list_projects_summary,
    page_evidence_data,
    pending_review_summary,
    project_detail_data,
)

_DIGEST_DAYS = 7
_MAX_SESSION_EVENTS = 500
_MAX_TOOL_CHARS = 5000
_RECENT_WORK = 7
_LEARNED_PAGES = 6
_QUIET_PROJECTS = 5
_CHART_WEEKS = 26
_DAY_LINES = 6
_PROJECT_LINES = 25
_MAX_JOURNAL_DAYS = 92
_WEB = Path(__file__).with_name("web")
_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
_STATIC = {
    f"/static/{file.relative_to(_WEB).as_posix()}": (file, _TYPES[file.suffix])
    for file in _WEB.rglob("*")
    if file.suffix in _TYPES
}
# Everything a page loads ships in this package; nothing comes from the internet.
_POLICY = (
    "default-src 'none'; style-src 'self'; script-src 'self'; font-src 'self'; img-src 'self'; connect-src 'self'; "
    "form-action 'self'; base-uri 'none'"
)


class _ReadOnlyStore(SQLiteStore):
    """Every connection opens the database read-only, so the browser cannot write."""

    def _open(self) -> sqlite3.Connection:
        uri = f"{self.database_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn


_INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>[^*\n]+)\*\*"
    r"|\[\[(?P<wiki>[^\]\n]+)\]\]"
    r"|\[(?P<label>[^\]\n]+)\]\((?P<url>[^)\s]+)\)"
)
_PAGE_PATH = re.compile(r"[\w-]+(?:/[\w.-]+)+")
_HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM = re.compile(r"(?P<indent>[ \t]*)(?P<marker>[-*+]|\d+[.)])\s+(?P<text>.*)")
_TABLE_SEPARATOR = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*")
_RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*")


def _href(url: str) -> str | None:
    if url.startswith(("https://", "http://")):
        return url
    if _PAGE_PATH.fullmatch(url):
        return "/page/" + quote(url)
    return None


def _link(href: str | None, label: str, source: str) -> str:
    return f'<a href="{escape(href)}">{escape(label)}</a>' if href else escape(source)


def _inline(text: str) -> str:
    """Render inline Markdown. All text is escaped; links go only to the web or wiki paths."""
    out, position = [], 0
    for match in _INLINE.finditer(text):
        out.append(escape(text[position : match.start()]))
        if match["code"] is not None:
            out.append(f"<code>{escape(match['code'])}</code>")
        elif match["bold"] is not None:
            out.append(f"<strong>{escape(match['bold'])}</strong>")
        elif match["wiki"] is not None:
            target = match["wiki"].split("|")[0].strip()
            out.append(_link(_href(target), target, match.group(0)))
        else:
            out.append(_link(_href(match["url"]), match["label"], match.group(0)))
        position = match.end()
    out.append(escape(text[position:]))
    return "".join(out)


def _list_html(items: list[tuple[int, bool, str]]) -> str:
    html: list[str] = []
    stack: list[tuple[int, str]] = []
    for depth, ordered, text in items:
        tag = "ol" if ordered else "ul"
        if stack and depth > stack[-1][0]:
            html.append(f"<{tag}>")
            stack.append((depth, tag))
        else:
            while stack and depth < stack[-1][0]:
                html.append(f"</li></{stack.pop()[1]}>")
            if stack and stack[-1][1] != tag:
                html.append(f"</li></{stack.pop()[1]}>")
            if stack:
                html.append("</li>")
            else:
                html.append(f"<{tag}>")
                stack.append((depth, tag))
        html.append(f"<li>{_inline(text)}")
    while stack:
        html.append(f"</li></{stack.pop()[1]}>")
    return "".join(html)


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _table_starts(lines: list[str], index: int) -> bool:
    return bool(
        lines[index].lstrip().startswith("|")
        and index + 1 < len(lines)
        and _TABLE_SEPARATOR.fullmatch(lines[index + 1])
    )


def _starts_block(lines: list[str], index: int) -> bool:
    line = lines[index]
    return bool(
        line.lstrip().startswith(("```", ">"))
        or _HEADING.fullmatch(line)
        or _RULE.fullmatch(line)
        or _LIST_ITEM.fullmatch(line)
        or _table_starts(lines, index)
    )


def render_markdown(text: str) -> str:
    """Render the Markdown used in wiki pages: headings, lists, tables, code, and quotes."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.lstrip()
        if not line.strip():
            index += 1
        elif stripped.startswith("```"):
            end = index + 1
            while end < len(lines) and not lines[end].lstrip().startswith("```"):
                end += 1
            out.append(f"<pre><code>{escape(chr(10).join(lines[index + 1 : end]))}</code></pre>")
            index = end + 1
        elif heading := _HEADING.fullmatch(line):
            level = len(heading[1])
            out.append(f"<h{level}>{_inline(heading[2])}</h{level}>")
            index += 1
        elif _RULE.fullmatch(line):
            out.append("<hr>")
            index += 1
        elif _table_starts(lines, index):
            header = "".join(f"<th>{_inline(cell)}</th>" for cell in _cells(line))
            rows, index = [], index + 2
            while index < len(lines) and lines[index].lstrip().startswith("|"):
                rows.append("".join(f"<td>{_inline(cell)}</td>" for cell in _cells(lines[index])))
                index += 1
            body = "".join(f"<tr>{row}</tr>" for row in rows)
            out.append(f'<div class="table"><table><tr>{header}</tr>{body}</table></div>')
        elif _LIST_ITEM.fullmatch(line):
            items: list[tuple[int, bool, str]] = []
            while index < len(lines) and (item := _LIST_ITEM.fullmatch(lines[index])):
                depth = len(item["indent"].expandtabs(4)) // 2
                items.append((depth, item["marker"][0].isdigit(), item["text"]))
                index += 1
                while (
                    index < len(lines)
                    and lines[index][:1] in {" ", "\t"}
                    and lines[index].strip()
                    and not _LIST_ITEM.fullmatch(lines[index])
                ):
                    depth, ordered, previous = items[-1]
                    items[-1] = (depth, ordered, f"{previous} {lines[index].strip()}")
                    index += 1
            out.append(_list_html(items))
        elif stripped.startswith(">"):
            quoted = []
            while index < len(lines) and lines[index].lstrip().startswith(">"):
                quoted.append(lines[index].lstrip()[1:].lstrip())
                index += 1
            out.append(f"<blockquote>{render_markdown(chr(10).join(quoted))}</blockquote>")
        else:
            paragraph = [line.strip()]
            index += 1
            while index < len(lines) and lines[index].strip() and not _starts_block(lines, index):
                paragraph.append(lines[index].strip())
                index += 1
            out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
    return "\n".join(out)


def _status_badge(status: str) -> str:
    clean = str(status or "unknown").lower()
    mapping = {
        "ok": ("ok", "OK"),
        "warning": ("warn", "WARN"),
        "error": ("err", "ERROR"),
        "unknown": ("", "UNKNOWN"),
        "disabled": ("", "OFF"),
    }
    cls, label = mapping.get(clean, ("", clean.upper()))
    extra = f" {cls}" if cls else ""
    return f'<span class="chip{extra}">[{escape(label)}]</span>'


def _layout(
    title: str,
    body: str,
    *,
    query: str = "",
    active_nav: str = "",
    pending_review: int = 0,
) -> str:
    review_label = f"Review ({pending_review})" if pending_review > 0 else "Review"
    nav_items = [
        ("/", "Map", "map"),
        ("/today", "Today", "today"),
        ("/projects", "Projects", "projects"),
        ("/timeline", "Timeline", "timeline"),
        ("/review", review_label, "review"),
        ("/health", "Health", "health"),
    ]
    nav_html = "".join(
        f'<a class="nav" href="{href}"'
        + (' aria-current="page"' if key == active_nav else "")
        + f">{escape(label)}</a>"
        for href, label, key in nav_items
    )
    on_map = active_nav == "map"
    combobox = ' role="combobox" aria-expanded="false" aria-controls="found" aria-autocomplete="list"' if on_map else ""
    found = '<ul id="found" class="found" role="listbox" aria-label="Matches" hidden></ul>' if on_map else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} · WikiBricks</title>"
        '<link rel="icon" href="/static/icon.svg" type="image/svg+xml">'
        '<link rel="stylesheet" href="/static/app.css">'
        + ('<script src="/static/map.js" defer></script>' if on_map else "")
        + ('<script src="/static/remote.js" defer></script>' if "data-remote=" in body else "")
        + '</head><body><a class="skip-link" href="#main">Skip to content</a>'
        '<header class="bar"><a class="brand" href="/">WikiBricks</a>'
        '<form class="find" action="/search" role="search">'
        '<label class="sr-only" for="wiki-search">Search topics, pages and sessions</label>'
        f'<input id="wiki-search" name="q" value="{escape(query)}" autocomplete="off"{combobox} '
        f'placeholder="Search topics, pages and sessions"><input type="hidden" name="sessions" value="1">{found}</form>'
        f'<nav aria-label="Primary">{nav_html}</nav></header>'
        + (body if on_map else f'<main id="main" class="read">{body}</main>')
        + "</body></html>"
    )


def _date(value: str | None) -> str:
    return escape(str(value or "")[:10])


def _datetime_short(value: str | None) -> str:
    if not value:
        return "unknown"
    text = str(value)
    if len(text) >= 16:
        return escape(f"{text[:10]} {text[11:16]} UTC")
    return escape(text[:10])


def _page_link(path: str, title: str) -> str:
    return f'<a href="/page/{quote(path)}">{escape(title)}</a>'


def _project_link(project_key: str, label: str) -> str:
    return f'<a href="/project/{quote(project_key)}">{escape(label)}</a>'


def _card(path: str, title: str, summary: str, meta: str) -> str:
    return (
        f'<article class="card"><h3>{_page_link(path, title)}</h3>'
        f'<p class="meta">{meta}</p><p>{escape(summary)}</p></article>'
    )


def _section(title: str, count: int | None, content: str, *, section_id: str | None = None) -> str:
    count_html = f' <span class="count">{count}</span>' if count is not None else ""
    id_attr = f' id="{escape(section_id)}"' if section_id else ""
    return f"<section{id_attr}><h2>{escape(title)}{count_html}</h2>{content}</section>"


def _nav_pending_count(store: _ReadOnlyStore) -> int:
    try:
        with store.connection() as conn:
            return int(pending_review_summary(conn)["pending_groups"])
    except Exception:
        return 0


def _day(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B}" + (f" {day.year}" if day.year != date.today().year else "")


def _when(at: datetime) -> str:
    """Say when something happened the way a person would."""
    days = (date.today() - at.date()).days
    if days <= 1:
        return f"{'today' if days <= 0 else 'yesterday'} {at:%H:%M}"
    return f"{at:%A}" if days < 7 else f"{at.day} {at:%b}" + (f" {at.year}" if at.year != date.today().year else "")


def _cut(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length].rsplit(" ", 1)[0] + "…"


def _map_link(path: str, title: str) -> str:
    return f'<a href="/?page={quote(path, safe="")}">{escape(short_title(title))}</a>'


def _today(store: _ReadOnlyStore, *, database_path: str | Path) -> str:
    """Where was I? The last pieces of work, what the wiki learned, and what went quiet."""
    now = datetime.now().astimezone()
    with store.connection() as conn:
        catalog = build_project_catalog(conn)
        sessions = sessions_as_work(conn, catalog=catalog)
        handoffs = {
            project["project_key"]: project["handoff"]
            for project in list_projects_summary(conn, catalog=catalog)["projects"]
            if project["handoff"]
        }
        review = pending_review_summary(conn)
        work = distinct(sessions)
        recent = [item for item in work if item.kind == "session" and not item.scheduled][:_RECENT_WORK]
        details = [(item, last_question(conn, item.session_id), filed_under(conn, item.session_id)) for item in recent]
        changed = pages_changed(conn, now - timedelta(days=7), now + timedelta(days=1))

    entries = []
    shown_handoffs = set()
    for item, question, topic in details:
        project = _project_link(item.project, item.label or "") if item.project else "no project"
        lines = f"<p>You last asked: {escape(_cut(question, 190))}</p>" if question else ""
        handoff = handoffs.get(item.project or "")
        if handoff and handoff["next_action"] and item.project not in shown_handoffs:
            shown_handoffs.add(item.project)
            lines += f"<p>Next step: {escape(_cut(handoff['next_action'], 190))}</p>"
        if topic:
            lines += f"<p>On the map: {_map_link(*topic)}</p>"
        entries.append(
            f"<li><h3>{_page_link(item.path, item.title)}</h3>"
            f'<p class="meta">{escape(_when(item.at))}, {project}</p>{lines}</li>'
        )
    recent_html = (
        f'<ol class="work">{"".join(entries)}</ol>'
        if entries
        else "<p>No sessions recorded yet. Work with one of your agents, or bring in earlier sessions with "
        "<code>wikibricks import</code>.</p>"
    )

    learned = "".join(
        f"<li>{_page_link(page['path'], short_title(page['title']))}{' (new)' if page['new'] else ''}"
        f"<p>{escape(_cut(page['summary'], 130))}</p>"
        + (
            f'<p class="meta">Now linked to {", ".join(_map_link(*link) for link in page["links"][:3])}</p>'
            if page["links"]
            else ""
        )
        + "</li>"
        for page in changed[:_LEARNED_PAGES]
    )
    learned_html = f'<ul class="notes">{learned}</ul>' if learned else "<p>No page changed in the last seven days.</p>"
    if len(changed) > _LEARNED_PAGES:
        learned_html += f'<p><a href="/digest">All {len(changed)} pages of this week</a></p>'

    by_project: dict[str, list[Work]] = {}
    for item in work:
        if item.project and not item.scheduled:
            by_project.setdefault(item.project, []).append(item)
    quiet = [
        items
        for items in by_project.values()
        if len(items) >= 4 and timedelta(days=14) <= now - items[0].at <= timedelta(days=75)
    ]
    quiet.sort(key=len, reverse=True)
    quiet_html = "".join(
        f"<li>{_project_link(items[0].project or '', short_title(items[0].label or ''))}"
        f"<p>{escape(_when(items[0].at))}: {_page_link(items[0].path, _cut(items[0].title, 90))}</p></li>"
        for items in quiet[:_QUIET_PROJECTS]
    )

    doctor = build_doctor_report(database_path, integrity=False)
    remote = doctor["sync"]["remote_job"]["set_up"]
    attention = _attention(doctor, review)
    body = (
        "<h1>Today</h1>"
        + (f'<ul class="callout">{attention}</ul>' if attention else "")
        + ('<p class="meta" data-remote="/remote?line=1">Remote curation: asking Databricks…</p>' if remote else "")
        + '<div class="today">'
        + _section("Pick up where you left off", None, recent_html)
        + "<div>"
        + _section("What your wiki learned this week", None, learned_html)
        + (_section("Gone quiet", None, f'<ul class="notes">{quiet_html}</ul>') if quiet_html else "")
        + "</div></div>"
    )
    return _layout("Today", body, active_nav="today", pending_review=int(review["pending_groups"]))


def _attention(doctor: dict[str, Any], review: dict[str, Any]) -> str:
    """List what needs a person, or nothing at all."""
    found = []
    database = doctor["database"]
    if database["status"] in {"error", "warning"}:
        found.append(("Database", database.get("remedy") or database.get("reason") or "Needs check"))
    if doctor["clients"]["status"] == "error":
        found.append(("Client configuration", doctor["clients"].get("remedy") or "Malformed MCP configuration"))
    for name, source in doctor["capture"]["sources"].items():
        if source["status"] == "error":
            found.append((f"Capture of {name}", source.get("remedy") or source.get("last_error_category") or "Failed"))
    if doctor["sync"]["status"] == "error":
        found.append(("Remote sync", doctor["sync"].get("remedy") or "Failed on the last attempt"))
    items = "".join(f'<li>{escape(name)}: {escape(text)} (<a href="/health">Health</a>)</li>' for name, text in found)
    groups, conflicts = int(review["pending_groups"]), int(review["pending_conflicts"])
    if groups or conflicts:
        items += f'<li>{groups} proposals and {conflicts} conflicts wait for you (<a href="/review">Review</a>)</li>'
    return items


def _digest(store: _ReadOnlyStore) -> str:
    since = (datetime.now(timezone.utc) - timedelta(days=_DIGEST_DAYS)).isoformat()
    with store.connection() as conn:
        changed = conn.execute(
            "SELECT p.path, v.title, v.page_type, v.content, v.version, v.created_at, v.created_by "
            "FROM pages p JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive') AND v.created_at >= ? "
            "ORDER BY v.created_at DESC",
            (since,),
        ).fetchall()
        meetings = conn.execute(
            "SELECT page_path, title, coalesce(source_updated_at, started_at, updated_at) FROM sessions "
            "WHERE harness = 'meeting-notes' AND coalesce(source_updated_at, started_at, updated_at) >= ? "
            "ORDER BY 3 DESC",
            (since,),
        ).fetchall()
        review_data = pending_review_summary(conn)
        totals = conn.execute(
            "SELECT (SELECT count(*) FROM pages p JOIN page_versions v "
            "ON v.version_id = p.current_version_id WHERE p.status = 'active' "
            "AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive')), "
            "(SELECT count(*) FROM sessions)"
        ).fetchone()
        undigested = len(undigested_pages(conn))
    cards = "".join(
        _card(
            row["path"],
            row["title"],
            str(json.loads(row["content"]).get("summary") or ""),
            ('<span class="chip new">new</span>' if row["version"] == 1 else '<span class="chip">updated</span>')
            + f'<span class="chip">{escape(row["path"].split("/")[0])}</span>'
            + f"{_date(row['created_at'])} · {escape(row['created_by'])}",
        )
        for row in changed
    )
    meeting_items = "".join(
        f'<li>{_page_link(row[0], row[1])} <span class="meta">{_date(row[2])}</span></li>'
        for row in meetings
    )
    review_cards = "".join(
        '<article class="card">'
        f"<p>{escape(group['reason'])}</p>"
        '<p class="meta">'
        + ", ".join(
            f"{escape(patch['operation'])} {_page_link(patch['path'], patch['path'])}"
            for patch in group["patches"]
        )
        + "</p>"
        f'<pre class="command">wikibricks sync review {escape(group["run_id"])} {escape(group["group_id"])}</pre>'
        "</article>"
        for group in review_data["groups"]
    )
    body = (
        f'<h1>Weekly digest</h1><p class="meta">{totals[0]} pages, {totals[1]} sessions, '
        f"{undigested} pages still without a short summary or key points</p>"
        + _section("Changed in the last 7 days", len(changed), f'<div class="cards">{cards}</div>')
        + _section("Meetings imported", len(meetings), f"<ul>{meeting_items}</ul>")
        + _section("Waiting for review", review_data["pending_groups"], f'<div class="cards">{review_cards}</div>')
    )
    return _layout("Weekly digest", body, pending_review=review_data["pending_groups"])


def _circle(x: float, y: float, count: int, most: int, href: str, label: str) -> str:
    radius = 2.2 + 6.8 * math.sqrt(count / most)
    return (
        f'<a href="{escape(href)}" tabindex="-1" aria-label="{escape(label)}"><title>{escape(label)}</title>'
        f'<circle class="hit" cx="{x}" cy="{y}" r="10"/><circle cx="{x}" cy="{y}" r="{radius:.1f}"/></a>'
    )


def _things(count: int) -> str:
    return f"{count} thing" + ("" if count == 1 else "s")


def _months(weeks: list[date], step: int) -> str:
    """Name a month above its first full week."""
    return "".join(
        f'<text x="{position * step + 2}" y="13">{week:%b}</text>'
        for position, week in enumerate(weeks)
        if position == 0 and week.day <= 21 or position and week.month != weeks[position - 1].month
    )


def _weeks() -> list[date]:
    this_week = monday(date.today())
    return [this_week - timedelta(weeks=back) for back in range(_CHART_WEEKS - 1, -1, -1)]


def _projects(store: _ReadOnlyStore) -> str:
    """What is alive? One row for each project, one dot for each week with work in it."""
    with store.connection() as conn:
        sessions = sessions_as_work(conn)
        pending = int(pending_review_summary(conn)["pending_groups"])
    by_project: dict[str, list[Work]] = {}
    for item in sessions:
        by_project.setdefault(item.project or "", []).append(item)
    unfiled = by_project.pop("", [])

    weeks, width = _weeks(), _CHART_WEEKS * 20
    weekly = {key: count_by(items, monday) for key, items in by_project.items()}
    most = max((count for counts in weekly.values() for count in counts.values()), default=1)
    small, active, quiet = [], [], []
    for key, items in by_project.items():
        work = distinct(items)
        if len(work) < 2 or items[0].at.date() < weeks[0]:
            small.append(items[0])
            continue
        counts = weekly[key]
        dots = "".join(
            _circle(
                position * 20 + 10,
                13,
                counts[week],
                most,
                f"/timeline?project={quote(key)}&since={week}&until={week + timedelta(days=6)}",
                f"{_things(counts[week])} in the week of {week.day} {week:%B}",
            )
            for position, week in enumerate(weeks)
            if week in counts
        )
        alive = (date.today() - items[0].at.date()).days < 14
        (active if alive else quiet).append(
            f"<tr><th scope=\"row\">{_project_link(key, short_title(items[0].label or key))}</th>"
            f'<td class="lane"><svg viewBox="0 0 {width} 26" role="group" aria-label="Weeks with work">'
            f'<line x1="0" x2="{width}" y1="13" y2="13"/>{dots}</svg></td>'
            f"<td>{_page_link(items[0].path, _cut(items[0].title, 52))}"
            f'<span class="meta"> {escape(_when(items[0].at))}</span></td></tr>'
        )

    def chart(rows: list[str]) -> str:
        return (
            '<div class="table"><table class="lanes"><thead><tr><th>Project</th>'
            f'<th class="lane"><svg viewBox="0 0 {width} 18" aria-hidden="true">{_months(weeks, 20)}</svg></th>'
            f"<th>Last worked on</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        )

    small_html = "".join(
        f"<li>{_project_link(item.project or '', short_title(item.label or ''))} "
        f'<span class="meta">{escape(_when(item.at))}</span></li>'
        for item in small
    )
    body = (
        "<h1>Projects</h1><p>Each dot is a week with work in it, and a larger dot means more of it. "
        "Click one to see what you did.</p>"
        + f'<h2>Active in the last two weeks <span class="count">{len(active)}</span></h2>'
        + (chart(active) if active else "<p>No project with more than one piece of work in this time.</p>")
        + (
            f"<details><summary>{len(quiet)} quiet project{'' if len(quiet) == 1 else 's'}</summary>"
            f"{chart(quiet)}</details>"
            if quiet
            else ""
        )
        + (
            f"<details><summary>{len(small)} small or older projects</summary>"
            f'<ul class="columns">{small_html}</ul></details>'
            if small
            else ""
        )
        + (
            f'<details id="unfiled"><summary>{len(unfiled)} sessions without a project</summary>'
            f"{_work_list(distinct(unfiled), with_day=True)}</details>"
            if unfiled
            else ""
        )
    )
    return _layout("Projects", body, active_nav="projects", pending_review=pending)


def _work_list(items: list[Work], *, with_day: bool = False) -> str:
    """One line for each piece of work: when, what, and how often it ran."""
    return (
        '<ul class="lines">'
        + "".join(
            "<li><small>"
            + escape("imported" if item.imported else _when(item.at) if with_day else f"{item.at:%H:%M}")
            + f"</small><span>{_page_link(item.path, _cut(item.title, 140))}"
            + (f' <span class="meta">{item.runs} sessions</span>' if item.runs > 1 else "")
            + (' <span class="meta">meeting</span>' if item.kind == "meeting" else "")
            + "</span></li>"
            for item in items
        )
        + "</ul>"
    )


def _project_detail(store: _ReadOnlyStore, project_key: str) -> tuple[int, str]:
    pending = _nav_pending_count(store)
    detail = project_detail_data(store, project_key)
    if detail["status"] == "ambiguous":
        candidates = detail["resolution"].get("candidates") or []
        cand_items = "".join(
            f"<li>{_project_link(c['project_key'], c['label'])} "
            f"(<code>{escape(c['project_key'])}</code>)</li>"
            for c in candidates
        )
        body = (
            f"<h1>Ambiguous project: {escape(project_key)}</h1>"
            "<p>Multiple projects match that label. Choose an explicit project key:</p>"
            f"<ul>{cand_items}</ul>"
        )
        return 200, _layout(f"Ambiguous: {project_key}", body, active_nav="projects", pending_review=pending)

    if detail["status"] != "ok":
        return (
            404,
            _layout(
                "Project not found",
                f"<h1>Project not found</h1><p>No resolved project for <code>{escape(project_key)}</code>.</p>"
                '<p><a href="/projects">Back to projects</a></p>',
                active_nav="projects",
                pending_review=pending,
            ),
        )

    pkey = detail["project_key"]
    with store.connection() as conn:
        work = distinct(item for item in sessions_as_work(conn) if item.project == pkey)
    res = detail["resolution"]
    briefing = detail["briefing"]

    warnings_html = ""
    if briefing.get("warnings"):
        w_items = "".join(
            f"<li><span class=\"chip warn\">{escape(w['kind'])}</span> {escape(w['message'])}</li>"
            for w in briefing["warnings"]
        )
        warnings_html = f'<div class="callout"><strong>Attention</strong><ul>{w_items}</ul></div>'

    # Latest handoff section
    if briefing.get("version", 0) > 0:
        decisions = "".join(f"<li>{escape(d)}</li>" for d in briefing.get("decisions") or [])
        completed = "".join(f"<li>{escape(c)}</li>" for c in briefing.get("completed") or [])
        open_items = "".join(f"<li>{escape(o)}</li>" for o in briefing.get("open_items") or [])
        handoff_html = (
            '<div class="card">'
            f'<p class="meta"><span class="chip ok">Handoff v{briefing["version"]}</span>'
            f'Last activity {_datetime_short(briefing.get("last_activity_at"))}'
            + (
                f' · <span class="chip">{escape(briefing["source_harness"])}</span>'
                if briefing.get("source_harness")
                else ""
            )
            + "</p>"
            + (
                f"<p><strong>Summary:</strong> {escape(briefing['summary'])}</p>"
                if briefing.get("summary")
                else ""
            )
            + (
                f"<p><strong>Next action:</strong> {escape(briefing['next_action'])}</p>"
                if briefing.get("next_action")
                else ""
            )
            + (f"<h3>Decisions</h3><ul>{decisions}</ul>" if decisions else "")
            + (f"<h3>Completed</h3><ul>{completed}</ul>" if completed else "")
            + (f"<h3>Open work</h3><ul>{open_items}</ul>" if open_items else "")
            + f'<p class="actions">{_page_link(f"projects/{pkey}/handoff", "Open full handoff page")}</p>'
            + "</div>"
        )
    else:
        handoff_html = (
            '<div class="card"><p class="meta">No handoff checkpoint saved for this project yet.</p>'
            f'<pre class="command">wikibricks handoff --project {escape(pkey)} --stdin</pre></div>'
        )

    # Scoped pages / decisions
    page_cards = "".join(
        _card(
            p["path"],
            p["title"],
            p["summary"],
            f'<span class="chip">{escape(p["page_type"])}</span>v{p["version"]} · '
            f'{_date(p["updated_at"])} · {escape(p["created_by"])}',
        )
        for p in detail["pages"]
    ) or '<p class="meta">No curated pages scoped to this project yet.</p>'

    evidence_html = '<p class="meta">No sessions or meetings belong to this project yet.</p>'
    if work:
        evidence_html = _work_list(work[:_PROJECT_LINES], with_day=True)
    if more := work[_PROJECT_LINES:]:
        evidence_html += f"<details><summary>{len(more)} more</summary>{_work_list(more, with_day=True)}</details>"

    # A command and a brief to copy; the browser never launches anything.
    resume_html = (
        '<div class="card">'
        f'<pre class="command">wikibricks resume --project {escape(shlex.quote(pkey))}</pre>'
        "<details><summary>Show copyable offline briefing</summary>"
        f"<pre>{escape(briefing['briefing'])}</pre></details></div>"
    )

    topic = res.get("topic_path")
    map_link = f' · <a href="/?page={quote(topic, safe="")}">Show on the map</a>' if topic else ""
    body = (
        f"<h1>{escape(res['label'] or pkey)}</h1>"
        f'<p class="meta"><code>{escape(pkey)}</code> · '
        f'<a href="/timeline?project={quote(pkey)}">Timeline</a>'
        + map_link
        + "</p>"
        + warnings_html
        + _section("Latest handoff", None, handoff_html, section_id="handoff")
        + _section("Linked decisions and pages", len(detail["pages"]), f'<div class="cards">{page_cards}</div>')
        + _section(
            "Meetings and source sessions",
            len(work),
            evidence_html,
            section_id="evidence",
        )
        + _section("Resume", None, resume_html, section_id="continue")
    )
    return 200, _layout(res["label"] or pkey, body, active_nav="projects", pending_review=pending)


def _day_from(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _timeline(store: _ReadOnlyStore, query: dict[str, list[str]]) -> str:
    """What did I do then? A calendar to pick a day from, and a journal of the chosen days."""
    wanted = (query.get("project", [""])[0] or "").strip()
    with store.connection() as conn:
        pending = int(pending_review_summary(conn)["pending_groups"])
        everything = sessions_as_work(conn)
        sessions = [item for item in everything if not wanted or item.project == wanted]
        # Without a date, open the last week that has work in it.
        latest = min(sessions[0].at.date(), date.today()) if sessions else date.today()
        if latest > date.today() - timedelta(days=7):
            latest = date.today()
        until = _day_from(query.get("until", [""])[0]) or latest
        since = _day_from(query.get("since", [""])[0]) or until - timedelta(days=6)
        midnight = datetime.min.time()
        changed = pages_changed(
            conn,
            datetime.combine(since, midnight).astimezone(),
            datetime.combine(until + timedelta(days=1), midnight).astimezone(),
        )
    labels = {item.project: item.label or item.project for item in reversed(everything) if item.project}
    scope = f"&project={quote(wanted)}" if wanted else ""

    weeks, counts, dots = _weeks(), count_by(sessions, lambda day: day), []
    for position, week in enumerate(weeks):
        for weekday in range(7):
            day = week + timedelta(days=weekday)
            if day in counts:
                dot = _circle(
                    position * 20 + 44,
                    weekday * 20 + 28,
                    counts[day],
                    max(counts.values()),
                    f"/timeline?since={day}&until={day}{scope}",
                    f"{_things(counts[day])} on {_day(day)}",
                )
                dots.append(f'<g class="chosen">{dot}</g>' if since <= day <= until else dot)
    calendar = (
        f'<svg class="calendar" viewBox="0 0 {_CHART_WEEKS * 20 + 36} 158" role="group" aria-label="Days with work">'
        f'<g transform="translate(34 0)">{_months(weeks, 20)}</g>'
        + "".join(f'<text x="0" y="{y}">{name}</text>' for y, name in ((32, "Mon"), (72, "Wed"), (112, "Fri")))
        + "".join(dots)
        + "</svg>"
    )

    days = []
    for back in range(min((until - since).days, _MAX_JOURNAL_DAYS - 1) + 1):
        day = until - timedelta(days=back)
        of_day = distinct(item for item in sessions if item.at.date() == day)
        pages = [] if wanted else [page for page in changed if page["at"].date() == day]
        if not of_day and not pages:
            continue
        by_project: dict[str, list[Work]] = {}
        for item in of_day:
            by_project.setdefault(item.project or "", []).append(item)
        blocks = []
        for key, items in sorted(by_project.items(), key=lambda entry: (entry[0] == "", -len(entry[1]))):
            title = _project_link(key, short_title(labels[key] or key)) if key else "No project"
            more = items[_DAY_LINES:]
            blocks.append(
                f"<h3>{title}</h3>{_work_list(items[:_DAY_LINES])}"
                + (f"<details><summary>{len(more)} more</summary>{_work_list(more)}</details>" if more else "")
            )
        if pages:
            names = ", ".join(_page_link(page["path"], short_title(page["title"])) for page in pages)
            blocks.append(f"<h3>Pages written</h3><p>{names}</p>")
        days.append(f'<section class="day"><h2>{_day(day)}</h2><div>{"".join(blocks)}</div></section>')

    length = (until - since).days + 1
    earlier = f"/timeline?since={since - timedelta(days=length)}&until={since - timedelta(days=1)}{scope}"
    later = f"/timeline?since={until + timedelta(days=1)}&until={until + timedelta(days=length)}{scope}"
    period = _day(until) if since == until else f"{_day(since)} to {_day(until)}"
    pager = f'<a class="button" href="{escape(earlier)}">Earlier</a>' + (
        f'<a class="button" href="{escape(later)}">Later</a>' if until < date.today() else ""
    )
    options = "".join(
        f'<option value="{escape(str(key))}"{" selected" if key == wanted else ""}>{escape(short_title(str(label)))}'
        "</option>"
        for key, label in sorted(labels.items(), key=lambda entry: str(entry[1]).lower())
    )
    body = (
        "<h1>Timeline</h1><p>Each dot is a day. Click one to read what you did.</p>"
        + calendar
        + '<form class="filters" action="/timeline">'
        f'<label>Project<select name="project"><option value="">All projects</option>{options}</select></label>'
        f'<label>From<input type="date" name="since" value="{since}"></label>'
        f'<label>To<input type="date" name="until" value="{until}"></label>'
        '<button type="submit">Show</button></form>'
        f'<div class="period"><p>{escape(period)}</p><p class="actions">{pager}</p></div>'
        + ("".join(days) or "<p>Nothing recorded in these days. Pick a dot in the calendar, or go to earlier days.</p>")
    )
    return _layout("Timeline", body, active_nav="timeline", pending_review=pending)


def _duration(milliseconds: int) -> str:
    minutes = max(1, round(milliseconds / 60000))
    hours, rest = divmod(minutes, 60)
    return " ".join(part for part in (f"{hours} h" if hours else "", f"{rest} min" if rest else "") if part)


def _schedule(status: dict[str, Any]) -> str:
    """Say a weekly cron schedule in words, and show any other one as it is."""
    schedule, zone = status["schedule"], status.get("timezone") or ""
    if schedule is None:
        return "It has no schedule."
    if schedule == "paused":
        return "Its schedule is paused."
    weekly = re.fullmatch(r"0 (\d+) (\d+) \? \* (\w{3})", schedule)
    days = {f"{date(2024, 1, day):%a}".upper(): f"{date(2024, 1, day):%A}" for day in range(1, 8)}
    if weekly and weekly[3] in days:
        return f"It runs every {days[weekly[3]]} at {int(weekly[2]):02}:{int(weekly[1]):02} {zone}."
    return f"Its schedule is {schedule} {zone}."


def _run_line(run: dict[str, Any], now: datetime) -> str:
    started = datetime.fromtimestamp(run["started_ms"] / 1000).astimezone()
    if run["ended_ms"]:
        took = _duration(run["ended_ms"] - run["started_ms"])
        return f"{run['state']}, started {_when(started)}, took {took}"
    if run["state"] == "queued":
        return f"queued, started {_when(started)}"
    return f"running, started {_when(started)}, {_duration(int((now - started).total_seconds() * 1000))} so far"


def _remote(config: WikiBricksConfig, *, line_only: bool) -> str:
    """Render what Databricks says about the job; remote.js puts it into Health and Today."""
    if not config.sync_profile:
        return ""
    status = remote_job_status(config)
    runs, now = status["runs"], datetime.now().astimezone()
    if line_only:
        text = status["problem"] or (f"Last run {_run_line(runs[0], now)}." if runs else "The job has not run yet.")
        if runs and not runs[0]["ended_ms"]:
            text = f"{_run_line(runs[0], now)}."
        return f'Remote curation: {escape(text)} <a href="/health#remote">Details</a>'
    link = f' <a href="{escape(status["url"])}">Open the job in Databricks</a>' if status["url"] else ""
    if status["problem"]:
        return f"<p>{escape(status['problem'])}{link}</p>"
    rows = ""
    for run in runs:
        started = datetime.fromtimestamp(run["started_ms"] / 1000).astimezone()
        ended = run["ended_ms"] or now.timestamp() * 1000
        style = {"finished": "ok", "failed": "err", "timed out": "err"}.get(run["state"], "")
        rows += (
            f'<tr><td><a href="{escape(run["url"] or "")}">{escape(_when(started))}</a></td>'
            f'<td><span class="chip {style}">{escape(run["state"])}</span></td>'
            f"<td>{_duration(int(ended - run['started_ms']))}{'' if run['ended_ms'] else ' so far'}</td></tr>"
        )
    table = f'<div class="table"><table><tr><th>Started</th><th>Result</th><th>Time</th></tr>{rows}</table></div>'
    return f"<p>{escape(_schedule(status))}{link}</p>" + (table if rows else "<p>The job has not run yet.</p>")


def _remote_section(sync: dict[str, Any]) -> str:
    """Show what this machine knows and leave a place for the answer from Databricks."""
    job = sync["remote_job"]
    if not job["set_up"]:
        return (
            '<div class="card"><p>Not set up, and local memory works without it. To archive your history and get '
            "weekly cleanup proposals, run <code>wikibricks setup lakebase --profile PROFILE</code>.</p></div>"
        )
    waiting = (
        f"{job['pending_messages']:,} messages were waiting for the job at the last sync "
        f"({_datetime_short(job['counted_at'])})."
        if job["counted_at"]
        else "The next sync counts the messages that wait for the job."
    )
    return (
        f'<div class="card"><p>{waiting}</p>'
        '<div data-remote="/remote" aria-live="polite">Asking Databricks…</div></div>'
    )


def _health(database_path: str | Path, *, check_integrity: bool = False) -> str:
    report = build_doctor_report(database_path, integrity=check_integrity)
    pending_groups = int(report["review"]["pending_groups"])
    db = report["database"]
    clients = report["clients"]
    act = report["observed_activity"]
    cap = report["capture"]
    sync = report["sync"]
    rev = report["review"]
    tools = report["optional_tools"]

    if db.get("integrity") == "not_checked":
        integrity_html = (
            '<p class="meta">Integrity: not checked (a full scan can take seconds on a large store). '
            '<a href="/health?integrity=1">Run integrity check</a></p>'
        )
    elif db.get("integrity"):
        integrity_html = f'<p class="meta">Integrity: {escape(str(db["integrity"]))}</p>'
    else:
        integrity_html = ""
    db_html = (
        '<div class="card">'
        f"<p>{_status_badge(db['status'])} Backend: <strong>{escape(db['backend'])}</strong> · "
        f"Accessible: {escape(str(db['accessible']))} · "
        f"Migrations: {db['schema_migrations']}/{db['expected_migrations']}</p>"
        + integrity_html
        + (f"<p class=\"meta\">Remedy: {escape(db['remedy'])}</p>" if db.get("remedy") else "")
        + "</div>"
    )

    client_rows = "".join(
        "<tr>"
        f"<td><strong>{escape(name)}</strong></td>"
        f"<td>{_status_badge(info['status'])}</td>"
        f"<td>{'yes' if info['configured'] else 'no'}</td>"
        f"<td>{info['observed_sessions']}</td>"
        f"<td>{escape(info.get('remedy') or info.get('note') or '')}</td></tr>"
        for name, info in sorted(clients["clients"].items())
    ) or '<tr><td colspan="5" class="meta">No client configs detected yet.</td></tr>'
    clients_html = (
        '<div class="card"><div class="table"><table>'
        "<tr><th>Client</th><th>Status</th><th>Configured</th><th>Sessions</th><th>Notes / Remedy</th></tr>"
        f"{client_rows}</table></div></div>"
    )

    cap_rows = "".join(
        "<tr>"
        f"<td><strong>{escape(name)}</strong></td>"
        f"<td>{_status_badge(src['status'])}</td>"
        f"<td>{'enabled' if src['enabled'] else 'disabled'}</td>"
        f"<td>{_datetime_short(src.get('last_success_at'))}</td>"
        f"<td>{_datetime_short(src.get('last_session_updated_at'))}</td>"
        f"<td>{src['backlog_pending']}</td>"
        f"<td>{escape(src.get('remedy') or src.get('last_error_category') or '')}</td></tr>"
        for name, src in cap["sources"].items()
    )
    cap_html = (
        '<div class="card">'
        f"<p>{_status_badge(cap['scheduler']['status'])} Scheduler: {escape(cap['scheduler']['note'])} "
        f"(last seen: {_datetime_short(cap['scheduler'].get('last_seen_at'))})</p>"
        '<div class="table"><table>'
        "<tr><th>Source</th><th>Status</th><th>Mode</th><th>Last poll</th><th>Last session update</th>"
        f"<th>Backlog</th><th>Remedy</th></tr>{cap_rows}</table></div></div>"
    )

    sync_html = (
        '<div class="card">'
        f"<p>{_status_badge(sync['status'])} Remote sync configured: {'yes' if sync['configured'] else 'no'} · "
        f"Pending outbox: {sync['pending_outbox']} · "
        f"Last remote success: {_datetime_short(sync.get('last_success_at'))} · "
        f"Local maintenance: {_status_badge(sync['local_maintenance']['status'])}</p>"
        + (f"<p class=\"meta\">Remedy: {escape(sync['remedy'])}</p>" if sync.get("remedy") else "")
        + "</div>"
    )

    tool_items = "".join(
        f"<li>{_status_badge(info['status'])} <strong>{escape(name)}</strong>: {escape(info['note'])}</li>"
        for name, info in sorted(tools.items())
    )
    activity_html = (
        '<div class="card">'
        f"<p>{_status_badge(act['status'])} Tool events recorded: {act['total_tool_events']} · "
        f"Last tool event: {_datetime_short(act.get('last_tool_event_at'))}</p>"
        f'<p class="meta">{escape(act.get("note") or "")}</p>'
        f"<h3>Optional tools</h3><ul class=\"plain-list\">{tool_items}</ul></div>"
    )

    review_html = (
        '<div class="card">'
        f"<p>{_status_badge(rev['status'])} Pending review groups: {rev['pending_groups']} · "
        f"Pending conflicts: {rev['pending_conflicts']}</p>"
        + (
            '<p><a href="/review">Open review inbox</a></p>'
            if rev["pending_groups"] or rev["pending_conflicts"]
            else ""
        )
        + "</div>"
    )

    body = (
        f"<h1>Health {_status_badge(report['overall_status'])}</h1>"
        f'<p class="meta">WikiBricks v{escape(report["installed_version"])} · '
        f"Read-only offline check at {_datetime_short(report['generated_at'])} · "
        'Matches <code>wikibricks doctor --json</code>.</p>'
        + _section("Database", None, db_html)
        + _section("Clients and MCP registration", len(clients["clients"]), clients_html)
        + _section("Incremental capture", None, cap_html)
        + _section("Sync and maintenance", None, sync_html)
        + _section("Remote curation", None, _remote_section(sync), section_id="remote")
        + _section("Review backlog", rev["pending_groups"], review_html)
        + _section("Observed activity and optional tools", None, activity_html)
    )
    return _layout("Health", body, active_nav="health", pending_review=pending_groups)


def _review_group_card(group: dict[str, Any]) -> str:
    state = str(group["state"])
    state_map = {
        "review_ready": ("ok", "READY"),
        "already_applied": ("ok", "ALREADY APPLIED"),
        "stale": ("warn", "STALE"),
        "conflict": ("err", "CONFLICT"),
        "partial_receipts": ("err", "PARTIAL RECEIPTS"),
    }
    cls, state_label = state_map.get(state, ("", state.upper()))
    risk = str(group["risk_class"])
    risk_cls = "chip warn" if risk == "high" else ("chip inferred" if risk == "medium" else "chip")
    ops_chips = "".join(f'<span class="chip">{escape(op)}</span>' for op in group["operations"])
    paths_html = ", ".join(_page_link(p, p) for p in group["affected_paths"])
    evidence_html = (
        f'<p class="meta">Evidence: {", ".join(f"<code>{escape(e)}</code>" for e in group["evidence_ids"])}</p>'
        if group["evidence_ids"]
        else ""
    )
    reasons_html = (
        f"<p><strong>Reason:</strong> {escape('; '.join(group['reasons']))}</p>"
        if group["reasons"]
        else ""
    )
    conflict_html = ""
    if group["conflict_reasons"]:
        citems = "".join(f"<li>{escape(r)}</li>" for r in group["conflict_reasons"])
        conflict_html = (
            '<div class="callout">'
            f'<span class="chip err">[{escape(state_label)}]</span> '
            "<strong>Requires attention before applying:</strong>"
            f'<ul class="plain-list">{citems}</ul></div>'
        )

    patch_blocks: list[str] = []
    for patch in group["patches"]:
        base_ver = f"base v{patch['base_version']}" if patch["base_version"] is not None else "new page"
        p_head = (
            f'<p class="meta"><span class="chip">{escape(patch["operation"])}</span> '
            f"{_page_link(patch['path'], patch['path'])} · {escape(base_ver)} · "
            f"preflight: <code>{escape(patch['preflight_status'])}</code></p>"
        )
        if patch["structural_change"]:
            sc = patch["structural_change"]
            patch_blocks.append(
                p_head
                + '<p><span class="chip inferred">[STRUCTURAL CHANGE]</span> '
                + f"{escape(sc['summary'])}</p>"
            )
        elif patch["diff"] and patch["diff"]["text"]:
            trunc = '<p class="meta">Diff truncated for readability.</p>' if patch["diff"]["truncated"] else ""
            patch_blocks.append(
                p_head
                + f'<pre class="diff"><code>{escape(patch["diff"]["text"])}</code></pre>'
                + trunc
            )
        else:
            patch_blocks.append(p_head + '<p class="meta">No text diff.</p>')

    cmd_blocks: list[str] = []
    for label, cmd in group["cli_commands"].items():
        pretty = label.replace("_", " ")
        cmd_blocks.append(
            f'<p class="meta"><strong>{escape(pretty)}:</strong></p>'
            f'<pre class="command">{escape(cmd)}</pre>'
        )

    return (
        '<article class="card">'
        f'<h3><span class="chip {cls}">[{escape(state_label)}]</span> '
        f'Group <code>{escape(group["group_id"])}</code> '
        f'<span class="{risk_cls}">risk: {escape(risk)}</span> {ops_chips}</h3>'
        f'<p class="meta">Run <code>{escape(group["run_id"])}</code> · '
        f'Preview ID <code>{escape(group["preview_id"])}</code> · '
        f'Published {_datetime_short(group.get("published_at"))}</p>'
        f'<p class="meta">Affected paths: {paths_html}</p>'
        + reasons_html
        + evidence_html
        + conflict_html
        + "".join(patch_blocks)
        + '<details><summary>Single-group CLI decision commands (read-only browser never writes)</summary>'
        + "".join(cmd_blocks)
        + "</details>"
        "</article>"
    )


def _review(store: _ReadOnlyStore) -> str:
    with store.connection() as conn:
        previews = list_pending_group_previews(conn)
    ready = previews["ready"]
    stale = previews["stale_or_conflicting"]
    total = previews["total_pending"]

    ready_html = (
        f'<div class="cards">{"".join(_review_group_card(g) for g in ready)}</div>'
        if ready
        else '<article class="card"><p class="meta">No clean curation groups awaiting approval.</p></article>'
    )
    stale_html = (
        f'<div class="cards">{"".join(_review_group_card(g) for g in stale)}</div>'
        if stale
        else '<article class="card"><p class="meta">No stale or conflicting proposals.</p></article>'
    )

    body = (
        "<h1>Review inbox</h1>"
        f'<p class="meta">{len(ready)} ready for review, '
        f"{len(stale)} stale or conflicting. "
        "Every command reviews and applies one group at a time via CLI with preview verification.</p>"
        + _section("Ready for review", len(ready), ready_html, section_id="ready")
        + _section("Stale & conflicting proposals", len(stale), stale_html, section_id="conflicts")
    )
    return _layout("Review", body, active_nav="review", pending_review=total)


def _search(store: _ReadOnlyStore, query: dict[str, list[str]]) -> str:
    text = query.get("q", [""])[0]
    project = (query.get("project", [""])[0] or "").strip() or None
    with_sessions = query.get("sessions") == ["1"]
    pending = _nav_pending_count(store)
    hits = store.search(text, num_results=50, project=project) if text.strip() else []
    if not with_sessions:
        hits = [hit for hit in hits if hit["page_type"] != "session"]
    paths = [hit["path"] for hit in hits if hit["page_type"] != "session"]
    summaries: dict[str, str] = {}
    if paths:
        with store.connection() as conn:
            rows = conn.execute(
                "SELECT p.path, v.content FROM pages p "
                "JOIN page_versions v ON v.version_id = p.current_version_id "
                f"WHERE p.path IN ({','.join('?' for _ in paths)})",
                paths,
            ).fetchall()
        summaries = {row[0]: str(json.loads(row[1]).get("summary") or "") for row in rows}
    proj_qs = f"&amp;project={quote(project)}" if project else ""
    toggle = (
        f'<a href="/search?q={quote(text)}{proj_qs}">Pages only</a>'
        if with_sessions
        else f'<a href="/search?q={quote(text)}&amp;sessions=1{proj_qs}">Include sessions</a>'
    )
    cards = "".join(
        _card(
            hit["path"],
            hit["title"],
            summaries.get(hit["path"]) or hit.get("snippet") or "",
            f'<span class="chip">{escape(hit["page_type"])}</span>{escape(hit["path"])}',
        )
        for hit in hits
    )
    scope_note = f" in project {escape(project)}" if project else ""
    body = (
        f'<h1>Search</h1><p class="meta">{len(hits)} results for “{escape(text)}”{scope_note} · {toggle}</p>'
        + (f'<div class="cards">{cards}</div>' if hits else "<p>Nothing found. Try fewer words or other ones.</p>")
    )
    return _layout(f"Search: {text}", body, query=text, pending_review=pending)


def _session(page: dict[str, Any], *, with_tools: bool, pending: int = 0) -> str:
    events = page["events"]
    messages = [event for event in events if event["kind"] in {"user", "assistant"}]
    shown = events if with_tools else messages
    items = []
    for event in shown[:_MAX_SESSION_EVENTS]:
        if event["kind"] in {"user", "assistant"}:
            items.append(
                f'<div class="event {escape(event["kind"])}"><p class="meta">{escape(event["kind"])}</p>'
                f"{render_markdown(event['content'])}</div>"
            )
        else:
            items.append(
                f"<details><summary>{escape(event['kind'])}</summary>"
                f"<pre>{escape(event['content'][:_MAX_TOOL_CHARS])}</pre></details>"
            )
    hidden = len(events) - len(messages)
    toggle = (
        f'<a href="/page/{quote(page["path"])}">Hide tool events</a>'
        if with_tools
        else f'<a href="/page/{quote(page["path"])}?tools=1">Show {hidden} tool events</a>'
        if hidden
        else ""
    )
    capped = (
        f'<p class="meta">Showing the first {_MAX_SESSION_EVENTS} of {len(shown)} events.</p>'
        if len(shown) > _MAX_SESSION_EVENTS
        else ""
    )
    body = (
        f"<h1>{escape(page['title'])}</h1><p class=\"meta\"><span class=\"chip\">session</span>"
        f"{_date(page['created_at'])} · {len(messages)} message{'' if len(messages) == 1 else 's'}"
        f"{' · ' + toggle if toggle else ''}</p>"
        + capped
        + "".join(items)
    )
    return _layout(page["title"], body, pending_review=pending)


def _without_title(body: str, title: str) -> str:
    """Drop a leading `# Title` line that repeats the page title shown above it."""
    match = re.match(r"\s*# (.+)\n", body)
    if match and match[1].strip().casefold() == title.strip().casefold():
        return body[match.end() :]
    return body


def _confidence_tier(link: dict[str, Any]) -> str:
    metadata = link.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    if isinstance(metadata, dict):
        for key in ("confidence_tier", "tier"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
        raw_conf = metadata.get("confidence")
        if isinstance(raw_conf, str) and raw_conf.strip():
            return raw_conf.strip().upper()
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            if raw_conf >= 0.95:
                return "EXTRACTED"
            if raw_conf >= 0.7:
                return "INFERRED"
            return "AMBIGUOUS"
    origin = str(link.get("origin") or "")
    if origin in {"manual", "extracted"}:
        return "EXTRACTED"
    if origin == "mention":
        return "AMBIGUOUS"
    return "INFERRED"


def _link_item(link: dict[str, Any]) -> str:
    link_type = str(link.get("link_type") or "related")
    tier = _confidence_tier(link)
    chip_class = "chip warn" if link_type == "contradicts" else "chip"
    return (
        f"<li>{_page_link(link['path'], link['title'])} "
        f'<span class="{chip_class}">{escape(link_type)}</span>'
        f'<span class="chip">{escape(tier)}</span></li>'
    )


def _render_evidence_panel(evidence: dict[str, Any]) -> str:
    explicit_items: list[str] = []
    for item in evidence["explicit"]:
        if item["available"] and item["path"]:
            fallback = (
                '<span class="chip">import time</span>'
                if item.get("uses_import_time_fallback")
                else ""
            )
            explicit_items.append(
                "<li>"
                '<span class="chip ok">[EXPLICIT CITATION]</span>'
                f'<span class="chip">{escape(item["kind"])}</span>'
                f"{_page_link(item['path'], item['title'])} "
                f'<span class="meta">({escape(item["runtime"])} · {_date(item.get("timestamp"))})</span>'
                f"{fallback}</li>"
            )
        else:
            explicit_items.append(
                "<li>"
                '<span class="chip warn">[EXPLICIT CITATION]</span>'
                f'<code>{escape(item["ref"])}</code> '
                '<span class="meta">[UNAVAILABLE: source pruned or absent]</span></li>'
            )

    inferred_items: list[str] = []
    for item in evidence["inferred"]:
        fallback = (
            '<span class="chip">import time</span>'
            if item.get("uses_import_time_fallback")
            else ""
        )
        link_html = (
            _page_link(item["path"], item["title"])
            if item.get("path")
            else f'<code>{escape(item["ref"])}</code>'
        )
        inferred_items.append(
            "<li>"
            '<span class="chip inferred">[INFERRED ASSOCIATION]</span>'
            f'<span class="chip">{escape(item["kind"])}</span>'
            f"{link_html} "
            f'<span class="meta">({escape(item["runtime"])} · {_date(item.get("timestamp"))})</span>'
            f"{fallback}</li>"
        )

    parts = [
        '<div class="card">',
        f'<p class="meta">Supporting page version: <strong>v{evidence["version"]}</strong> · '
        f'Recorded {_datetime_short(evidence.get("updated_at"))} by {escape(evidence["created_by"])}</p>',
    ]
    if explicit_items:
        parts.append(f'<h3>Explicit citations</h3><ul class="plain-list">{"".join(explicit_items)}</ul>')
    else:
        parts.append('<p class="meta">No explicit source citations recorded on this version.</p>')
    if inferred_items:
        parts.append(f'<h3>Inferred associations</h3><ul class="plain-list">{"".join(inferred_items)}</ul>')
    parts.append(f'<p class="meta">{escape(evidence["note"])}</p></div>')
    return _section(
        "How did we learn this?",
        len(evidence["explicit"]) + len(evidence["inferred"]),
        "".join(parts),
        section_id="evidence",
    )


def _page(store: _ReadOnlyStore, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
    pending = _nav_pending_count(store)
    page = store.read_page(path)
    if page is None:
        return (
            404,
            _layout("Not found", f"<h1>Not found</h1><p>No page at {escape(path)}.</p>", pending_review=pending),
        )
    if page["page_type"] == "session":
        return 200, _session(page, with_tools=query.get("tools") == ["1"], pending=pending)
    outgoing = (
        list(page["outgoing_links"])
        if "outgoing_links" in page
        else store.graph_neighbors(page["path"])
    )
    with store.connection() as conn:
        if "incoming_links" in page:
            backlinks = list(page["incoming_links"])
        else:
            rows = conn.execute(
                "SELECT source.path, v.title, l.link_type, l.origin, l.metadata FROM links l "
                "JOIN pages source ON source.page_id = l.source_page_id "
                "JOIN pages target ON target.page_id = l.target_page_id "
                "JOIN page_versions v ON v.version_id = source.current_version_id "
                "WHERE target.path = ? AND source.status = 'active' ORDER BY source.path",
                (page["path"],),
            ).fetchall()
            backlinks = [
                {
                    "path": row[0],
                    "title": row[1],
                    "link_type": row[2],
                    "origin": row[3],
                    "metadata": json.loads(row[4]) if row[4] else {},
                }
                for row in rows
            ]
        evidence = page_evidence_data(conn, page)

    history = store.history(page["path"])
    content = page["content"]
    contradictions: dict[str, dict[str, Any]] = {}
    for link in (*outgoing, *backlinks):
        if link.get("link_type") == "contradicts" and link["path"] not in contradictions:
            contradictions[link["path"]] = link
    contradiction_html = ""
    if contradictions:
        peers = ", ".join(
            _page_link(item["path"], item["title"]) for item in contradictions.values()
        )
        contradiction_html = (
            '<div class="callout">'
            '<span class="chip warn">contradicts</span> '
            f"Conflicting claims recorded with {peers}."
            "</div>"
        )
    outgoing_items = "".join(_link_item(link) for link in outgoing)
    backlink_items = "".join(_link_item(link) for link in backlinks)
    history_items = "".join(
        f"<li>v{version['version']} · {_date(version['created_at'])} · {escape(version['created_by'])}</li>"
        for version in history
    )
    tags = "".join(f'<span class="chip">{escape(tag)}</span>' for tag in page["tags"])
    body = (
        f"<h1>{escape(page['title'])}</h1>"
        f'<p class="meta"><span class="chip">{escape(page["page_type"])}</span>{escape(page["path"])} · '
        f"v{page['version']} · updated {_date(page['updated_at'])} by {escape(page['created_by'])} · "
        f'<a href="/?page={quote(page["path"], safe="")}">Show on the map</a> {tags}</p>'
        f'<p class="summary">{escape(str(content.get("summary") or ""))}</p>'
        + contradiction_html
        + f'<div class="body">{render_markdown(_without_title(str(content.get("body") or ""), page["title"]))}</div>'
        + _render_evidence_panel(evidence)
        + '<div class="links">'
        + _section("Links to", len(outgoing), f"<ul>{outgoing_items}</ul>")
        + _section("Linked from", len(backlinks), f"<ul>{backlink_items}</ul>")
        + "</div>"
        + _section("History", len(history), f'<ul class="history">{history_items}</ul>')
    )
    return 200, _layout(page["title"], body, pending_review=pending)


def _map(store: _ReadOnlyStore) -> str:
    """The first screen. The lists work as text; map.js draws the chart from /map.json."""
    with store.connection() as conn:
        data = map_data(conn)
        pending = int(pending_review_summary(conn)["pending_groups"])
    pages = data["pages"]

    def entry(page: dict[str, Any]) -> str:
        path = escape(page["path"], quote=True)
        return f'<a href="/page/{quote(page["path"])}" data-page="{path}">{escape(page["label"])}</a>'

    def folder(name: str, members: list[dict[str, Any]], attributes: str) -> str:
        entries = "".join(f"<li>{entry(page)}</li>" for page in sorted(members, key=lambda page: page["title"].lower()))
        return (
            f"<details {attributes}><summary>{escape(name)}<span>{len(members)}</span></summary>"
            f"<ul>{entries}</ul></details>"
        )

    folders = [
        folder(group["name"], [page for page in pages if page["group"] == index], f'data-group="{index}"')
        for index, group in enumerate(data["groups"])
    ]
    loose = [page for page in pages if page["group"] is None]
    if loose:
        folders.append(folder("Few or no links yet", loose, 'class="loose"'))
    recent = "".join(
        f"<li><small>{escape(page['updated'])}</small>{entry(page)}</li>"
        for page in sorted(pages, key=lambda page: page["updated"], reverse=True)[:14]
    )
    filed = sum(session["page"] is not None for session in data["sessions"])
    if pages:
        status = "Drawing the map"
        overview = (
            "<h1>Your knowledge</h1><p>Search or click a dot to see what a topic is connected to. "
            "Zoom in for more names and for the sessions around each topic.</p>"
            f'<p class="meta">{len(pages):,} pages and {len(data["links"]):,} links. {filed:,} of '
            f"{len(data['sessions']):,} sessions are filed under a topic and drawn here. "
            "Search finds the others too.</p>"
            f"<h3>Recently updated</h3><ul>{recent}</ul>"
        )
    else:
        status = (
            "Nothing on the map yet. Topics appear after your agents save pages, or after "
            "<code>wikibricks import</code> brings in earlier sessions."
        )
        overview = "<h1>Your knowledge</h1><p>Run <code>wikibricks doctor</code> to check that capture works.</p>"
    body = (
        '<main id="main" class="atlas">'
        f'<nav class="groups" aria-label="Groups"><h2>Groups</h2>{"".join(folders)}</nav>'
        '<div class="chart"><canvas id="map" tabindex="0" role="img" '
        'aria-label="Map of linked pages. Arrow keys move it, plus and minus zoom, 0 shows all groups. '
        'The list of groups holds the same pages."></canvas>'
        f'<p id="map-state" class="chart-state" role="status">{status}</p>'
        '<div class="chart-foot"><p class="scale"><i></i><i></i><i></i>more links and sessions'
        '<i class="loose"></i>few or no links<i class="session"></i>session</p>'
        '<span class="zoom">'
        '<button type="button" class="button" id="zoom-out">Zoom out</button>'
        '<button type="button" class="button" id="zoom-in">Zoom in</button>'
        '<button type="button" class="button" id="zoom-all">All groups</button></span></div></div>'
        f'<aside id="topic" class="topic" aria-label="Selected topic">{overview}</aside></main>'
    )
    return _layout("Map", body, active_nav="map", pending_review=pending)


def route(database_path: str | Path, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
    """Return the status and HTML for one read-only GET request."""
    if path == "/health":
        return 200, _health(database_path, check_integrity="1" in query.get("integrity", []))
    if path == "/remote":  # a fragment for remote.js, and the only page that needs a connection
        return 200, _remote(load_config(), line_only="line" in query)
    store = _ReadOnlyStore(database_path)
    if path in ("/", "/graph"):  # /graph was the address of the map before 0.20.0
        return 200, _map(store)
    if path == "/today":
        return 200, _today(store, database_path=database_path)
    if path == "/digest":
        return 200, _digest(store)
    if path == "/projects":
        return 200, _projects(store)
    if path.startswith("/project/"):
        return _project_detail(store, path[len("/project/") :])
    if path == "/timeline":
        return 200, _timeline(store, query)
    if path == "/review":
        return 200, _review(store)
    if path == "/search":
        return 200, _search(store, query)
    if path.startswith("/page/"):
        return _page(store, path[len("/page/") :], query)
    return 404, _layout("Not found", "<h1>Not found</h1>")


def make_server(database_path: str | Path, *, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send_html(self, status: int, html: str) -> None:
            self._send(status, "text/html; charset=utf-8", html.encode("utf-8"))

        def _send(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", _POLICY)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            bound = self.server.server_address[1]
            if self.headers.get("Host") not in {f"{name}:{bound}" for name in (host, "localhost", "127.0.0.1")}:
                self._send_html(403, _layout("Forbidden", "<h1>Forbidden</h1>"))
                return
            url = urlsplit(self.path)
            if url.path in _STATIC:
                file, content_type = _STATIC[url.path]
                self._send(200, content_type, file.read_bytes())
                return
            if url.path == "/map.json":
                with _ReadOnlyStore(database_path).connection() as conn:
                    self._send(200, "application/json", json.dumps(map_data(conn), ensure_ascii=False).encode())
                return
            status, html = route(database_path, unquote(url.path), parse_qs(url.query))
            self._send_html(status, html)

        def do_POST(self) -> None:  # noqa: N802 - http.server API
            self._send_html(
                405,
                _layout("Method Not Allowed", "<h1>Method Not Allowed</h1><p>Browser view is read-only.</p>"),
            )

        def log_message(self, *_args: Any) -> None:
            pass

    return ThreadingHTTPServer((host, port), Handler)


def serve(database_path: str | Path, *, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = make_server(database_path, host=host, port=port)
    print(f"WikiBricks is browsable at http://{host}:{port}/ (Ctrl-C stops it)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = ["make_server", "render_markdown", "route", "serve"]
