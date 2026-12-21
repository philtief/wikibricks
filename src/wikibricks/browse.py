"""A local, read-only web view of the wiki: Today, projects, timeline, graph, review, health, and pages."""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from wikibricks.continuation import safe_cli_command
from wikibricks.curation.digest import undigested_pages
from wikibricks.curation.graph_analysis import analyze_wiki_graph
from wikibricks.curation.planning import list_pending_group_previews
from wikibricks.doctor import build_doctor_report
from wikibricks.projects import list_projects
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks.web_queries import (
    MAX_FOCUSED_GRAPH_NODES,
    focused_graph_data,
    harness_activity_summary,
    list_projects_summary,
    page_evidence_data,
    pending_review_summary,
    project_detail_data,
    query_timeline,
    today_dashboard_data,
)

_DIGEST_DAYS = 7
_MAX_SESSION_EVENTS = 500
_MAX_TOOL_CHARS = 5000
_MAX_GRAPH_NODES = 25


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


_STYLE = """
:root{--ink:#1d2433;--muted:#525c70;--line:#dce0e8;--card:#fff;--page:#f6f7f9;--accent:#b83219;
--ok:#166534;--ok-bg:#eaf7ee;--warn:#92400e;--warn-bg:#fef3c7;--err:#991b1b;--err-bg:#fee2e2;
--chip:#eef0f4;--code:#f1f3f6}
@media (prefers-color-scheme:dark){:root{--ink:#e6e8ee;--muted:#a2abc0;--line:#2c3342;--card:#1a1f2b;
--page:#12161f;--accent:#ff7a5c;--ok:#86efac;--ok-bg:#143022;--warn:#fde68a;--warn-bg:#382a12;
--err:#fca5a5;--err-bg:#3b181b;--chip:#252c3a;--code:#222a38}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:16px/1.55 -apple-system,BlinkMacSystemFont,
"Segoe UI",Helvetica,Arial,sans-serif;overflow-wrap:anywhere}
.skip-link{position:absolute;left:-9999px;top:0;background:var(--accent);color:#fff;padding:.4rem .8rem;z-index:20}
.skip-link:focus{left:.5rem;top:.5rem;border-radius:4px}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);border:0}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{
outline:2px solid var(--accent);outline-offset:2px}
header{display:flex;flex-wrap:wrap;gap:.65rem 1.1rem;align-items:center;padding:.75rem 1.25rem;
border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:10}
.brand{font-weight:700;color:var(--ink);text-decoration:none;margin-right:.25rem}
nav{display:flex;flex-wrap:wrap;gap:.45rem .95rem;align-items:center}
.nav{color:var(--muted);text-decoration:none;font-weight:500;padding:.15rem .25rem;border-radius:4px}
.nav:hover,.nav[aria-current="page"]{color:var(--accent);font-weight:600}
header form{flex:1 1 13rem;min-width:10rem;max-width:24rem;margin-left:auto}
header input{width:100%;padding:.42rem .7rem;border:1px solid var(--line);border-radius:6px;
background:var(--page);color:var(--ink);font:inherit}
main{max-width:68rem;margin:0 auto;padding:1.25rem}
a{color:var(--accent)}
h1{font-size:1.65rem;line-height:1.25;margin:.2rem 0 .6rem}
h2{font-size:1.15rem;margin:1.75rem 0 .65rem}
section>h2{display:flex;justify-content:space-between;align-items:baseline;gap:.5rem;flex-wrap:wrap}
.count{color:var(--muted);font-weight:400;font-size:.9rem}
.cards{display:grid;gap:.75rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.85rem 1rem;min-width:0}
.card h3{margin:0;font-size:1rem;line-height:1.35}
.card h3 a{color:var(--ink);text-decoration:none}
.card h3 a:hover{color:var(--accent)}
.card p{margin:.35rem 0 0}
.actions{display:flex;flex-wrap:wrap;gap:.45rem .85rem;margin-top:.55rem;font-size:.9rem}
.meta{color:var(--muted);font-size:.86rem}
.chip{display:inline-block;background:var(--chip);border:1px solid var(--line);border-radius:4px;
padding:.02rem .42rem;margin-right:.3rem;margin-bottom:.2rem;font-size:.78rem;font-weight:500;
white-space:nowrap}
.chip.new,.chip.warn{background:var(--warn-bg);color:var(--warn);border-color:var(--warn)}
.chip.ok{background:var(--ok-bg);color:var(--ok);border-color:var(--ok)}
.chip.err{background:var(--err-bg);color:var(--err);border-color:var(--err)}
.chip.inferred{border-style:dashed}
.callout{background:var(--card);border:1px solid var(--accent);border-left:4px solid var(--accent);
border-radius:0 8px 8px 0;padding:.75rem 1rem;margin:1rem 0}
.summary{font-size:1.05rem;background:var(--card);border-left:4px solid var(--accent);
padding:.8rem 1rem;border-radius:0 8px 8px 0;margin:1rem 0 1.25rem}
.body{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.5rem 1.25rem 1rem;min-width:0}
.body h2:first-child{margin-top:1rem}
code{background:var(--code);padding:.05rem .3rem;border-radius:4px;font-size:.86em}
pre{background:var(--code);padding:.75rem;border-radius:6px;overflow-x:auto;max-width:100%}
pre code{padding:0;background:none}
.table{overflow-x:auto;max-width:100%}
table{border-collapse:collapse;margin:.6rem 0;width:100%;overflow-wrap:break-word}
th,td{border:1px solid var(--line);padding:.4rem .6rem;text-align:left;vertical-align:top}
th{white-space:nowrap;overflow-wrap:normal}
td:first-child{white-space:nowrap}
blockquote{margin:.6rem 0;padding:0 1rem;border-left:3px solid var(--line);color:var(--muted)}
.links,.grid,.two-col{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:1rem;align-items:start}
.links>*,.grid>*,.two-col>*{min-width:0}
@media (max-width:720px){.links,.grid,.two-col{grid-template-columns:minmax(0,1fr)}
header form{margin-left:0;max-width:none}.filters label,.filter-bar label{width:100%}
.filters select,.filters input,.filter-bar select,.filter-bar input{max-width:100%;width:100%}}
.links ul,.history,.plain-list{padding-left:1.15rem;margin:.35rem 0}
.graph-canvas{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.9rem;overflow-x:auto}
.graph-canvas svg{max-width:100%;height:auto;display:block;margin:0 auto}
.members{display:flex;flex-wrap:wrap;gap:.35rem .65rem;margin:.55rem 0 0;padding:0;list-style:none}
.event{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.35rem 1rem;margin:.6rem 0}
.event.user{border-left:4px solid var(--accent)}
details{margin:.5rem 0}
details>summary{cursor:pointer;font-weight:500}
details pre{white-space:pre-wrap}
.command{font-family:ui-monospace,Menlo,monospace;font-size:.84rem;background:var(--code);padding:.45rem .65rem;
border-radius:6px;overflow-x:auto;border:1px solid var(--line)}
.filters{display:flex;flex-wrap:wrap;gap:.65rem;align-items:end;background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:.75rem 1rem;margin:1rem 0}
.filters label{display:flex;flex-direction:column;font-size:.82rem;color:var(--muted);gap:.2rem;
min-width:0;max-width:100%}
.filters select,.filters input{padding:.38rem .55rem;border:1px solid var(--line);border-radius:6px;
background:var(--page);color:var(--ink);font:inherit;font-size:.9rem;max-width:14rem}
.filters button{padding:.42rem .85rem;border:1px solid var(--accent);background:var(--accent);color:#fff;
border-radius:6px;font:inherit;font-size:.9rem;cursor:pointer}
.totals-bar{margin-top:2rem;padding:.75rem 1rem;border-top:1px solid var(--line);color:var(--muted);
font-size:.88rem;display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;justify-content:space-between}
.filter-bar{display:flex;flex-wrap:wrap;gap:.55rem .75rem;align-items:flex-end;margin:.75rem 0 1rem;
padding:.75rem;background:var(--surface);border:1px solid var(--line);border-radius:10px}
.filter-bar label{display:flex;flex-direction:column;gap:.2rem;font-size:.82rem;color:var(--muted)}
.filter-bar input,.filter-bar select{padding:.38rem .55rem;border:1px solid var(--line);border-radius:6px;
background:var(--page);color:var(--ink);font:inherit;font-size:.88rem;max-width:12rem}
.filter-bar button{padding:.42rem .85rem;border:1px solid var(--accent);background:var(--accent);color:#fff;
border-radius:6px;font:inherit;font-size:.88rem;cursor:pointer}
.graph-split{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);gap:1rem;align-items:start}
.legend{display:flex;flex-wrap:wrap;gap:.5rem 1rem;align-items:center;background:var(--surface);
border:1px solid var(--line);border-radius:10px;padding:.65rem .85rem;margin:0 0 1rem;
font-size:.8rem;color:var(--muted)}
.legend-item{display:inline-flex;align-items:center;gap:.35rem}
.line-sample{display:inline-block;width:22px;height:0;border-top:2px solid #5d6678}
.line-sample.inferred{border-top-style:dotted;border-top-color:#7c3aed}
.line-sample.contradicts{border-top-style:dashed;border-top-color:#c4361d}
.line-sample.new-rel{border-top:3px solid #166534}
.box-sample{display:inline-block;width:15px;height:11px;border-radius:3px;background:#eef0f4;border:1.5px solid #5d6678}
.box-sample.stale{border-style:dashed;border-color:#b45309;background:#fef3c7}
.box-sample.focus{border:3px double #c4361d;background:#fff5f2}
.box-sample.updated{border-color:#0f766e;background:#ecfeff}
pre.diff{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:.7rem;
overflow-x:auto;font-size:.82rem;line-height:1.45;margin:.5rem 0}
@media(max-width:860px){.graph-split{grid-template-columns:1fr}}
"""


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
        ("/", "Today", "today"),
        ("/projects", "Projects", "projects"),
        ("/timeline", "Timeline", "timeline"),
        ("/graph", "Graph", "graph"),
        ("/review", review_label, "review"),
        ("/health", "Health", "health"),
    ]
    nav_html = "".join(
        f'<a class="nav" href="{href}"'
        + (' aria-current="page"' if key == active_nav else "")
        + f">{escape(label)}</a>"
        for href, label, key in nav_items
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} · WikiBricks</title><style>{_STYLE}</style></head><body>"
        '<a class="skip-link" href="#main">Skip to content</a>'
        '<header><a class="brand" href="/">WikiBricks</a>'
        f'<nav aria-label="Primary">{nav_html}</nav>'
        '<form action="/search" role="search">'
        '<label class="sr-only" for="wiki-search">Search memory</label>'
        f'<input id="wiki-search" name="q" value="{escape(query)}" '
        'placeholder="Search the wiki" aria-label="Search">'
        f"</form></header><main id=\"main\">{body}</main></body></html>"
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


def _today(store: _ReadOnlyStore, *, database_path: str | Path) -> str:
    data = today_dashboard_data(store)
    doctor = build_doctor_report(database_path, integrity=False)
    pending_groups = int(data["review"]["pending_groups"])
    pending_conflicts = int(data["review"]["pending_conflicts"])

    # 1. Continue working (top projects with handoff + direct evidence links)
    if data["continue_projects"]:
        continue_cards = []
        for proj in data["continue_projects"]:
            pkey = proj["project_key"]
            handoff = proj.get("handoff")
            last_str = _datetime_short(proj.get("last_activity_at"))
            harness = proj.get("last_harness")
            harness_chip = f'<span class="chip">{escape(harness)}</span>' if harness else ""
            lines: list[str] = []
            if handoff:
                if handoff.get("decisions"):
                    lines.append(f"<p><strong>Decision:</strong> {escape(handoff['decisions'][0])}</p>")
                elif handoff.get("summary"):
                    lines.append(f"<p>{escape(handoff['summary'])}</p>")
                if handoff.get("next_action"):
                    lines.append(f"<p><strong>Next:</strong> {escape(handoff['next_action'])}</p>")
            else:
                lines.append(
                    f'<p class="meta">{proj["session_count"]} session(s) recorded · no handoff checkpoint yet.</p>'
                )
            continue_cards.append(
                '<article class="card">'
                f"<h3>{_project_link(pkey, proj['label'])}</h3>"
                f'<p class="meta">{harness_chip}Last active {last_str}</p>'
                + "".join(lines)
                + '<div class="actions">'
                f'<a href="/project/{quote(pkey)}">Open project</a>'
                f'<a href="/project/{quote(pkey)}#handoff">Preview handoff</a>'
                f'<a href="/project/{quote(pkey)}#evidence">View sources</a>'
                "</div></article>"
            )
        continue_html = f'<div class="cards">{"".join(continue_cards)}</div>'
    else:
        continue_html = (
            '<article class="card"><h3>No projects recorded yet</h3>'
            '<p class="meta">Save a project checkpoint with <code>wikibricks handoff --project my-proj --stdin</code> '
            'or import sessions to start building local project memory offline.</p></article>'
        )

    # 2. Needs attention (directly sourced from shared doctor report + review inbox + unfiled)
    attention_items: list[str] = []
    if doctor["database"]["status"] in {"error", "warning"}:
        attention_items.append(
            f"<li>{_status_badge(doctor['database']['status'])} Database: "
            f"{escape(doctor['database'].get('remedy') or doctor['database'].get('reason') or 'Needs check')} "
            '(<a href="/health">Health</a>)</li>'
        )
    if doctor["clients"]["status"] == "error":
        attention_items.append(
            f"<li>{_status_badge('error')} Client config: "
            f"{escape(doctor['clients'].get('remedy') or 'Malformed MCP config')} "
            '(<a href="/health">Health</a>)</li>'
        )
    for src_name, src_info in doctor["capture"]["sources"].items():
        if src_info["status"] == "error":
            attention_items.append(
                f"<li>{_status_badge('error')} Capture ({escape(src_name)}): "
                f"{escape(src_info.get('remedy') or src_info.get('last_error_category') or 'Failed')} "
                '(<a href="/health">Health</a>)</li>'
            )
    if doctor["sync"]["status"] == "error":
        attention_items.append(
            f"<li>{_status_badge('error')} Remote sync: "
            f"{escape(doctor['sync'].get('remedy') or 'Failed on last attempt')} "
            '(<a href="/health">Health</a>)</li>'
        )
    if pending_groups > 0 or pending_conflicts > 0:
        attention_items.append(
            f"<li>{_status_badge('warning')} {pending_groups} review group(s), "
            f'{pending_conflicts} conflict(s) awaiting decision (<a href="/review">Open review</a>)</li>'
        )
    if data["unfiled_count"] > 0:
        attention_items.append(
            f"<li>{_status_badge('warning')} {data['unfiled_count']} unfiled or ambiguous session(s) "
            '(<a href="/projects#unfiled">Inspect unfiled</a>)</li>'
        )
    if attention_items:
        attention_html = f'<div class="card"><ul class="plain-list">{"".join(attention_items)}</ul></div>'
    else:
        attention_html = (
            f'<div class="card"><p>{_status_badge("ok")} No actionable issues detected. '
            '<a href="/health">View full health report</a></p></div>'
        )

    # 3. Recent changes (pages + recent meetings)
    recent_cards: list[str] = []
    for item in data["recent_pages"]:
        chip = '<span class="chip new">new</span>' if item["version"] == 1 else '<span class="chip">updated</span>'
        section_chip = f'<span class="chip">{escape(item["path"].split("/")[0])}</span>'
        recent_cards.append(
            _card(
                item["path"],
                item["title"],
                item["summary"],
                f"{chip}{section_chip}{_date(item['created_at'])} · {escape(item['created_by'])}",
            )
        )
    for mtg in data["recent_meetings"]:
        fallback = '<span class="chip">import time</span>' if mtg["uses_import_time_fallback"] else ""
        recent_cards.append(
            '<article class="card">'
            f"<h3>{_page_link(mtg['path'], mtg['title'])}</h3>"
            f'<p class="meta"><span class="chip">meeting</span>{fallback}{_date(mtg["timestamp"])}</p>'
            "</article>"
        )
    recent_html = (
        f'<div class="cards">{"".join(recent_cards)}</div>'
        if recent_cards
        else '<article class="card"><p class="meta">No page changes or meetings in the last 7 days.</p></article>'
    )

    # 4. Activity by harness (distinct sessions by actual runtime, with unknown category and explicit UTC dates)
    if data["harness_activity"]:
        rows = "".join(
            "<tr>"
            f"<td><strong>{escape(h['runtime'])}</strong></td>"
            f"<td>{h['session_count']}</td>"
            f"<td>{_date(h['first_at']) if h['first_at'] else 'unknown'} to "
            f"{_date(h['last_at']) if h['last_at'] else 'unknown'}"
            + (' <span class="chip">import time</span>' if h["uses_import_time_fallback"] else "")
            + "</td></tr>"
            for h in data["harness_activity"]
        )
        harness_html = (
            '<div class="card"><div class="table"><table>'
            "<tr><th>Runtime</th><th>Sessions</th><th>UTC range</th></tr>"
            f"{rows}</table></div></div>"
        )
    else:
        harness_html = '<div class="card"><p class="meta">No recorded sessions yet.</p></div>'

    totals = data["totals"]
    totals_bar = (
        '<div class="totals-bar">'
        f"<span>Totals: {totals['projects']} projects · {totals['pages']} pages · "
        f"{totals['sessions']} sessions</span>"
        '<span><a href="/digest">Weekly digest</a> · <a href="/timeline">Full timeline</a></span>'
        "</div>"
    )

    body = (
        "<h1>Today</h1>"
        '<div class="two-col">'
        + _section("Continue working", len(data["continue_projects"]), continue_html)
        + _section("Needs attention", len(attention_items), attention_html)
        + "</div>"
        '<div class="two-col">'
        + _section("Recent changes", len(recent_cards), recent_html)
        + _section("Activity by harness", len(data["harness_activity"]), harness_html)
        + "</div>"
        + totals_bar
    )
    return _layout("Today", body, active_nav="today", pending_review=pending_groups)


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


def _projects(store: _ReadOnlyStore) -> str:
    with store.connection() as conn:
        data = list_projects_summary(conn)
        pending = int(pending_review_summary(conn)["pending_groups"])
    projects = data["projects"]
    unfiled = data["unfiled"]

    if projects:
        cards = []
        for proj in projects:
            pkey = proj["project_key"]
            handoff = proj.get("handoff")
            handoff_chip = (
                f'<span class="chip ok">handoff v{handoff["version"]}</span>'
                if handoff
                else '<span class="chip">no handoff</span>'
            )
            harness_chip = (
                f'<span class="chip">{escape(proj["last_harness"])}</span>'
                if proj.get("last_harness")
                else ""
            )
            summary = handoff["summary"] if handoff and handoff.get("summary") else ""
            cards.append(
                '<article class="card">'
                f"<h3>{_project_link(pkey, proj['label'])}</h3>"
                f'<p class="meta">{handoff_chip}{harness_chip}<code>{escape(pkey)}</code> · '
                f'{proj["session_count"]} sessions · last active {_datetime_short(proj.get("last_activity_at"))}</p>'
                + (f"<p>{escape(summary)}</p>" if summary else "")
                + '<div class="actions">'
                f'<a href="/project/{quote(pkey)}">Open project</a>'
                f'<a href="/timeline?project={quote(pkey)}">Timeline</a>'
                f'<a href="/graph?project={quote(pkey)}">Project graph</a>'
                "</div></article>"
            )
        projects_html = f'<div class="cards">{"".join(cards)}</div>'
    else:
        projects_html = (
            '<article class="card"><p class="meta">No projects resolved yet. '
            "Configure projects in <code>~/.wikibricks/config.yml</code> or save a handoff.</p></article>"
        )

    if unfiled:
        unfiled_rows = "".join(
            '<article class="card">'
            f"<h3>{_page_link(item['path'], item['title'] or item['path'])}</h3>"
            f'<p class="meta"><span class="chip warn">{escape(item["reason"])}</span>'
            f'<span class="chip">{escape(item["harness"])}</span>'
            f"{_date(item.get('activity_at'))}</p></article>"
            for item in unfiled
        )
        unfiled_html = f'<div class="cards">{unfiled_rows}</div>'
    else:
        unfiled_html = '<p class="meta">No unfiled or ambiguous sessions.</p>'

    body = (
        "<h1>Projects</h1>"
        + _section("Resolved projects", len(projects), projects_html)
        + _section("Unfiled and ambiguous sessions", len(unfiled), unfiled_html, section_id="unfiled")
    )
    return _layout("Projects", body, active_nav="projects", pending_review=pending)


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

    # Meetings and source sessions (#evidence)
    meeting_cards = "".join(
        '<article class="card">'
        f"<h3>{_page_link(m['path'], m['title'])}</h3>"
        f'<p class="meta"><span class="chip">meeting</span>'
        + ('<span class="chip">import time</span>' if m["uses_import_time_fallback"] else "")
        + f'{_datetime_short(m["timestamp"])}</p></article>'
        for m in detail["meetings"]
    )
    session_cards = "".join(
        '<article class="card">'
        f"<h3>{_page_link(s['path'], s['title'])}</h3>"
        f'<p class="meta"><span class="chip">{escape(s["runtime"])}</span>'
        + ('<span class="chip">import time</span>' if s["uses_import_time_fallback"] else "")
        + f'{_datetime_short(s["timestamp"])}</p>'
        + (
            f'<pre class="command">{escape(cmd)}</pre>'
            if s["resumable"]
            and (cmd := safe_cli_command(project_key=pkey, reopen_session_id=s["external_id"], confirm=True))
            else ""
        )
        + "</article>"
        for s in detail["sessions"]
    )
    evidence_html = (
        f'<div class="cards">{meeting_cards}{session_cards}</div>'
        if (meeting_cards or session_cards)
        else '<p class="meta">No source sessions or meetings scoped to this project yet.</p>'
    )

    # Continuation options (read-only selectable CLI commands + copyable brief; never launches anything)
    resume_cmd = safe_cli_command(project_key=pkey, confirm=False) or f"wikibricks resume --project {pkey}"
    cont_cmds = [resume_cmd]
    if res.get("omnigent_project_id"):
        for agent in ("codex-native", "claude-native", "cursor-native"):
            cmd = safe_cli_command(project_key=pkey, continue_with=agent, confirm=True)
            if cmd:
                cont_cmds.append(cmd)
    continuation_html = (
        '<div class="card">'
        '<p class="meta">Read-only CLI commands (browser never launches agents or writes state):</p>'
        + "".join(f'<pre class="command">{escape(cmd)}</pre>' for cmd in cont_cmds)
        + "<details><summary>Show copyable offline briefing</summary>"
        f"<pre>{escape(briefing['briefing'])}</pre></details></div>"
    )

    body = (
        f"<h1>{escape(res['label'] or pkey)}</h1>"
        f'<p class="meta"><code>{escape(pkey)}</code> · '
        f'<a href="/timeline?project={quote(pkey)}">Timeline</a> · '
        f'<a href="/graph?project={quote(pkey)}">Focused graph</a></p>'
        + warnings_html
        + _section("Latest handoff", None, handoff_html, section_id="handoff")
        + _section("Linked decisions and pages", len(detail["pages"]), f'<div class="cards">{page_cards}</div>')
        + _section(
            "Meetings and source sessions",
            len(detail["meetings"]) + len(detail["sessions"]),
            evidence_html,
            section_id="evidence",
        )
        + _section("Continuation options", None, continuation_html, section_id="continue")
    )
    return 200, _layout(res["label"] or pkey, body, active_nav="projects", pending_review=pending)


def _timeline(store: _ReadOnlyStore, query: dict[str, list[str]]) -> str:
    def _first(key: str) -> str:
        vals = query.get(key)
        return vals[0].strip() if vals and vals[0] else ""

    with store.connection() as conn:
        pending = int(pending_review_summary(conn)["pending_groups"])
        data = query_timeline(
            conn,
            project=_first("project") or None,
            harness=_first("harness") or None,
            event_type=_first("type") or None,
            since=_first("since") or None,
            until=_first("until") or None,
            before_ts=_first("before_ts") or None,
            before_type=_first("before_type") or None,
            before_id=_first("before_id") or None,
        )

    filters = data["filters"]
    proj_options = ['<option value="">All projects</option>'] + [
        f'<option value="{escape(p["project_key"])}"'
        + (" selected" if filters["project"] == p["project_key"] else "")
        + f">{escape(p['label'])} ({escape(p['project_key'])})</option>"
        for p in data["available_projects"]
    ]
    harness_options = ['<option value="">All harnesses</option>'] + [
        f'<option value="{escape(h)}"'
        + (" selected" if filters["harness"] == h else "")
        + f">{escape(h)}</option>"
        for h in sorted(set(data["available_harnesses"]) | {"curation"})
    ]
    type_options = ['<option value="">All event types</option>'] + [
        f'<option value="{etype}"'
        + (" selected" if filters["type"] == etype else "")
        + f">{escape(label)}</option>"
        for etype, label in (
            ("session", "Session"),
            ("meeting", "Meeting"),
            ("handoff", "Handoff"),
            ("page", "Page version"),
            ("review", "Review outcome"),
        )
    ]

    filter_form = (
        '<form class="filters" action="/timeline" method="get">'
        f'<label>Project<select name="project">{"".join(proj_options)}</select></label>'
        f'<label>Harness<select name="harness">{"".join(harness_options)}</select></label>'
        f'<label>Event type<select name="type">{"".join(type_options)}</select></label>'
        f'<label>Since (UTC)<input type="date" name="since" value="{escape(filters["since"])}"></label>'
        f'<label>Until (UTC)<input type="date" name="until" value="{escape(filters["until"])}"></label>'
        '<button type="submit">Apply filters</button>'
        '<a class="nav" href="/timeline">Reset</a>'
        "</form>"
    )

    if data["items"]:
        cards = []
        for item in data["items"]:
            ts_badge = (
                '<span class="chip">import time</span>'
                if item["uses_import_time_fallback"]
                else '<span class="chip">source time</span>'
            )
            cards.append(
                '<article class="card">'
                f"<h3>{_page_link(item['path'], item['title'])}</h3>"
                f'<p class="meta"><span class="chip">{escape(item["type"])}</span>'
                f'<span class="chip">{escape(item["harness"])}</span>'
                f"{ts_badge}{_datetime_short(item['timestamp'])}</p>"
                + (f"<p>{escape(item['summary'])}</p>" if item.get("summary") else "")
                + "</article>"
            )
        list_html = f'<div class="cards">{"".join(cards)}</div>'
    else:
        list_html = '<article class="card"><p class="meta">No timeline events match the current filters.</p></article>'

    pager_html = ""
    if data["has_more"] and data["next_cursor"]:
        params = {k: v for k, v in filters.items() if v}
        params.update(data["next_cursor"])
        next_href = f"/timeline?{urlencode(params)}"
        pager_html = f'<p class="actions"><a href="{escape(next_href)}">Older events &rarr;</a></p>'

    body = (
        "<h1>Timeline</h1>"
        "<p class=\"meta\">Ordered deterministically by UTC time descending, event type, and stable ID.</p>"
        + filter_form
        + _section("Events", len(data["items"]), list_html)
        + pager_html
    )
    return _layout("Timeline", body, active_nav="timeline", pending_review=pending)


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
        f'<div class="cards">{cards}</div>'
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
        f'<a href="/graph?focus={quote(page["path"])}">Inspect in graph</a> {tags}</p>'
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


def _find_dot() -> str | None:
    found = shutil.which("dot")
    if found:
        return found
    homebrew_dot = Path("/opt/homebrew/bin/dot")
    return str(homebrew_dot) if homebrew_dot.is_file() else None


def _dot_escape(value: str) -> str:
    return " ".join(value.split()).replace("\\", "\\\\").replace('"', '\\"')


def _truncate(value: str, limit: int = 24) -> str:
    cleaned = " ".join(value.split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _select_graph_subset(
    pages: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    analysis: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    page_by_path = {page["path"]: page for page in pages}
    node_metrics = analysis.get("node_metrics") or {}
    ordered_paths: list[str] = []
    seen: set[str] = set()
    for group in (analysis.get("hub_pages") or [], analysis.get("bridge_pages") or []):
        for item in group:
            path = item["path"]
            if path in page_by_path and path not in seen:
                seen.add(path)
                ordered_paths.append(path)
    remaining = sorted(
        (
            path
            for path, metrics in node_metrics.items()
            if metrics.get("degree", 0) > 0 and path in page_by_path and path not in seen
        ),
        key=lambda p: (-int(node_metrics[p]["degree"]), p),
    )
    for path in remaining:
        if len(ordered_paths) >= _MAX_GRAPH_NODES:
            break
        seen.add(path)
        ordered_paths.append(path)
    selected_paths = ordered_paths[:_MAX_GRAPH_NODES]
    selected_set = set(selected_paths)
    nodes = [page_by_path[path] for path in selected_paths]
    seen_edges: set[tuple[str, str, str]] = set()
    subset_edges: list[dict[str, Any]] = []
    for edge in edges:
        src, tgt = edge["source_path"], edge["target_path"]
        link_type = str(edge.get("link_type") or "related")
        key = (src, tgt, link_type)
        if src in selected_set and tgt in selected_set and src != tgt and key not in seen_edges:
            seen_edges.add(key)
            subset_edges.append(edge)
    return nodes, subset_edges


def _graph_url(filters: dict[str, Any], *, focus_override: str | None = None) -> str:
    params: dict[str, str] = {}
    for key in ("project", "depth", "kind", "harness", "since", "confidence", "changed_since"):
        val = filters.get(key)
        if val is not None and str(val).strip() != "":
            if key in {"kind", "confidence"} and str(val) == "all":
                continue
            params[key] = str(val).strip()
    focus_val = focus_override if focus_override is not None else str(filters.get("focus") or "").strip()
    if focus_val:
        params["focus"] = focus_val
    return f"/graph?{urlencode(params)}" if params else "/graph"


def _freshness_badge(freshness: str, age_days: float | None = None) -> str:
    if freshness == "stale":
        suffix = f" ({int(age_days)}d)" if age_days is not None else ""
        return f'<span class="chip warn">[STALE{suffix}]</span>'
    if freshness == "updated":
        return '<span class="chip new">[UPDATED]</span>'
    if freshness == "fresh":
        return '<span class="chip ok">[FRESH]</span>'
    return '<span class="chip">[AGE UNKNOWN]</span>'


def _edge_confidence_badge(edge: dict[str, Any]) -> str:
    tier = str(edge.get("confidence_tier") or "INFERRED")
    bucket = str(edge.get("confidence_bucket") or "inferred")
    cls = "chip warn" if bucket == "contradicts" else ("chip ok" if bucket == "explicit" else "chip inferred")
    return f'<span class="{cls}">[{escape(tier)}]</span>'


def _edge_date_html(edge: dict[str, Any]) -> str:
    parts: list[str] = []
    if edge.get("is_new"):
        parts.append('<span class="chip new">[NEW]</span>')
    if edge.get("date_known") and edge.get("created_at"):
        parts.append(f'<span class="meta">edge created {_date(edge["created_at"])}</span>')
    else:
        parts.append('<span class="meta">edge date unknown</span>')
    return " ".join(parts)


def _render_dot_svg(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str | None:
    dot_bin = _find_dot()
    if not dot_bin:
        return None
    node_ids = {node["path"]: f"n{idx}" for idx, node in enumerate(nodes)}
    lines = [
        "digraph G {",
        '  rankdir=LR; bgcolor="transparent";',
        '  node [shape=box, style="rounded,filled", fillcolor="#eef0f4", color="#c4361d",'
        ' fontname="Helvetica", fontsize=11, fontcolor="#1d2433"];',
        '  edge [color="#5d6678", fontname="Helvetica", fontsize=9, fontcolor="#5d6678"];',
    ]
    for node in nodes:
        nid = node_ids[node["path"]]
        title_txt = str(node.get("title") or node["path"])
        freshness = str(node.get("freshness") or "")
        is_focus = bool(node.get("is_focus"))
        suffix = ""
        if is_focus:
            suffix = " [FOCUS]"
        elif freshness == "stale":
            suffix = " [STALE]"
        elif freshness == "updated":
            suffix = " [UPDATED]"
        label = _dot_escape(_truncate(title_txt, limit=20) + suffix)
        href = _dot_escape(str(node.get("href") or ("/page/" + quote(node["path"]))))
        tooltip_parts = [f"{title_txt} ({node['path']})"]
        if freshness:
            tooltip_parts.append(f"freshness: {freshness}")
        tooltip = _dot_escape(" | ".join(tooltip_parts))
        attrs = [f'label="{label}"', f'href="{href}"', f'tooltip="{tooltip}"']
        if is_focus:
            attrs.append('fillcolor="#fff5f2"')
            attrs.append('color="#c4361d"')
            attrs.append("peripheries=2")
            attrs.append("penwidth=1.8")
        elif freshness == "stale":
            attrs.append('style="rounded,filled,dashed"')
            attrs.append('fillcolor="#fef3c7"')
            attrs.append('color="#b45309"')
        elif freshness == "updated":
            attrs.append('fillcolor="#ecfeff"')
            attrs.append('color="#0f766e"')
        lines.append(f"  {nid} [{', '.join(attrs)}];")
    for edge in edges:
        src_id = node_ids[edge["source_path"]]
        tgt_id = node_ids[edge["target_path"]]
        link_type = str(edge.get("link_type") or "related")
        bucket = str(edge.get("confidence_bucket") or "")
        tier = str(edge.get("confidence_tier") or "")
        is_new = bool(edge.get("is_new"))
        edge_label = link_type
        if tier:
            edge_label = f"{link_type} [{tier}]"
        if is_new:
            edge_label = f"{edge_label} [NEW]"
        attrs = [f'label="{_dot_escape(edge_label)}"']
        if link_type == "contradicts" or bucket == "contradicts":
            attrs.append('color="#c4361d"')
            attrs.append("style=dashed")
            attrs.append("penwidth=2.0")
        elif bucket == "inferred":
            attrs.append('color="#7c3aed"')
            attrs.append("style=dotted")
        elif is_new:
            attrs.append('color="#166534"')
            attrs.append("penwidth=2.4")
        elif bucket == "explicit":
            attrs.append('color="#334155"')
        if is_new and bucket != "explicit":
            attrs.append("penwidth=2.4")
        lines.append(f"  {src_id} -> {tgt_id} [{', '.join(attrs)}];")
    lines.append("}")
    dot_source = "\n".join(lines) + "\n"
    try:
        completed = subprocess.run(
            [dot_bin, "-Tsvg"],
            input=dot_source,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    match = re.search(r"<svg\b.*</svg>", completed.stdout, re.DOTALL)
    return match.group(0) if match else None


def _render_fallback_svg(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    if not nodes:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 120" role="img" '
            'aria-label="Knowledge graph overview">'
            '<text x="320" y="64" text-anchor="middle" fill="#5d6678" font-size="14">'
            "No linked pages match these filters."
            "</text></svg>"
        )
    width, height = 820, 480
    cx, cy = width / 2.0, height / 2.0
    rx, ry = 315.0, 185.0
    positions: dict[str, tuple[float, float]] = {}
    focus_nodes = [n for n in nodes if n.get("is_focus")]
    outer_nodes = [n for n in nodes if not n.get("is_focus")]
    if focus_nodes:
        positions[focus_nodes[0]["path"]] = (cx, cy)
        ring = outer_nodes + focus_nodes[1:]
        ring_count = len(ring)
        for idx, node in enumerate(ring):
            angle = (2.0 * math.pi * idx / max(1, ring_count)) - (math.pi / 2.0)
            positions[node["path"]] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))
    else:
        count = len(nodes)
        for idx, node in enumerate(nodes):
            if count == 1:
                positions[node["path"]] = (cx, cy)
            else:
                angle = (2.0 * math.pi * idx / count) - (math.pi / 2.0)
                positions[node["path"]] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        'role="img" aria-label="Knowledge graph">'
    ]
    for edge in edges:
        x1, y1 = positions[edge["source_path"]]
        x2, y2 = positions[edge["target_path"]]
        bucket = str(edge.get("confidence_bucket") or "")
        is_conflict = edge.get("link_type") == "contradicts" or bucket == "contradicts"
        is_inferred = bucket == "inferred"
        is_new = bool(edge.get("is_new"))
        if is_conflict:
            stroke = "#c4361d"
            dash = ' stroke-dasharray="6,3"'
            sw = "2.2"
        elif is_inferred:
            stroke = "#7c3aed"
            dash = ' stroke-dasharray="2,3"'
            sw = "2.2" if is_new else "1.5"
        elif is_new:
            stroke = "#166534"
            dash = ""
            sw = "2.6"
        else:
            stroke = "#64748b"
            dash = ""
            sw = "1.5"
        edge_title = str(edge.get("link_type") or "related")
        if edge.get("confidence_tier"):
            edge_title += f" [{edge['confidence_tier']}]"
        if is_new:
            edge_title += " [NEW]"
        parts.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{stroke}" stroke-width="{sw}"{dash}>'
            f"<title>{escape(edge_title)}</title></line>"
        )
    for node in nodes:
        x, y = positions[node["path"]]
        title_txt = str(node.get("title") or node["path"])
        freshness = str(node.get("freshness") or "")
        is_focus = bool(node.get("is_focus"))
        suffix = " [FOCUS]" if is_focus else (" [STALE]" if freshness == "stale" else "")
        label = _truncate(title_txt, limit=18) + suffix
        box_w = max(92, min(186, len(label) * 6.8 + 18))
        box_h = 30
        href = escape(str(node.get("href") or ("/page/" + quote(node["path"]))), quote=True)
        tooltip = escape(f"{title_txt} ({node['path']})" + (f" [{freshness}]" if freshness else ""))
        fill = "#eef0f4"
        stroke = "#c4361d"
        dash = ""
        sw = "1.2"
        if is_focus:
            fill = "#fff5f2"
            stroke = "#c4361d"
            sw = "2.2"
        elif freshness == "stale":
            fill = "#fef3c7"
            stroke = "#b45309"
            dash = ' stroke-dasharray="4,3"'
        elif freshness == "updated":
            fill = "#ecfeff"
            stroke = "#0f766e"
        outer_ring = (
            f'<rect x="{x - box_w / 2 - 3:.1f}" y="{y - box_h / 2 - 3:.1f}" '
            f'width="{box_w + 6:.1f}" height="{box_h + 6:.1f}" rx="8" '
            'fill="none" stroke="#c4361d" stroke-width="1"/>'
            if is_focus
            else ""
        )
        parts.append(
            f'<a href="{href}">'
            f"<title>{tooltip}</title>"
            f"{outer_ring}"
            f'<rect x="{x - box_w / 2:.1f}" y="{y - box_h / 2:.1f}" '
            f'width="{box_w:.1f}" height="{box_h}" rx="6" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}"{dash}/>'
            f'<text x="{x:.1f}" y="{y + 4:.1f}" text-anchor="middle" '
            f'fill="#1d2433" font-size="11">{escape(label)}</text>'
            "</a>"
        )
    parts.append("</svg>")
    return "".join(parts)


def _graph_svg(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    if not nodes:
        return _render_fallback_svg([], [])
    return _render_dot_svg(nodes, edges) or _render_fallback_svg(nodes, edges)


def _graph_filter_bar(
    filters: dict[str, Any],
    available_projects: list[dict[str, Any]],
    available_harnesses: list[str],
) -> str:
    proj_opts = ['<option value="">Global overview / all</option>'] + [
        f'<option value="{escape(p["project_key"], quote=True)}"'
        + (" selected" if filters.get("project") == p["project_key"] else "")
        + f">{escape(p['label'])} ({escape(p['project_key'])})</option>"
        for p in available_projects
    ]
    kind_choices = [
        ("all", "All types"),
        ("page", "Curated pages"),
        ("handoff", "Handoffs"),
        ("session", "Sessions"),
        ("meeting", "Meetings"),
        ("contradicts", "Link: contradicts"),
        ("cites", "Link: cites"),
        ("extends", "Link: extends"),
        ("supersedes", "Link: supersedes"),
        ("related", "Link: related"),
    ]
    kind_opts = [
        f'<option value="{val}"' + (" selected" if filters.get("kind", "all") == val else "") + f">{lbl}</option>"
        for val, lbl in kind_choices
    ]
    harness_opts = ['<option value="">All harnesses</option>'] + [
        f'<option value="{escape(h, quote=True)}"'
        + (" selected" if filters.get("harness") == h else "")
        + f">{escape(h)}</option>"
        for h in available_harnesses
    ]
    conf_choices = [
        ("all", "All confidence"),
        ("explicit", "Explicit only"),
        ("inferred", "Inferred / ambiguous"),
        ("contradicts", "Contradictions only"),
    ]
    conf_opts = [
        f'<option value="{val}"'
        + (" selected" if filters.get("confidence", "all") == val else "")
        + f">{lbl}</option>"
        for val, lbl in conf_choices
    ]
    depth_val = int(filters.get("depth") or 1)
    depth_opts = (
        f'<option value="1"{" selected" if depth_val == 1 else ""}>1 hop</option>'
        f'<option value="2"{" selected" if depth_val == 2 else ""}>2 hops</option>'
    )
    return (
        '<form class="filter-bar" action="/graph" method="get" aria-label="Graph filters">'
        f'<label>Project<select name="project">{"".join(proj_opts)}</select></label>'
        f'<label>Focus page<input name="focus" value="{escape(str(filters.get("focus") or ""), quote=True)}" '
        'placeholder="topics/example"></label>'
        f'<label>Depth<select name="depth">{depth_opts}</select></label>'
        f'<label>Kind<select name="kind">{"".join(kind_opts)}</select></label>'
        f'<label>Harness<select name="harness">{"".join(harness_opts)}</select></label>'
        f'<label>Confidence<select name="confidence">{"".join(conf_opts)}</select></label>'
        '<label>Since<input type="date" name="since" '
        f'value="{escape(str(filters.get("since") or ""), quote=True)}"></label>'
        '<label>Compare since<input type="date" name="changed_since" '
        f'value="{escape(str(filters.get("changed_since") or ""), quote=True)}"></label>'
        '<button type="submit">Apply</button>'
        '<a href="/graph">Global overview</a>'
        "</form>"
    )


def _graph_legend() -> str:
    return (
        '<div class="legend" aria-label="Graph legend">'
        '<span class="legend-item"><span class="line-sample"></span> '
        "Solid: Explicit link [EXPLICIT]</span>"
        '<span class="legend-item"><span class="line-sample inferred"></span> '
        "Dotted: Inferred/ambiguous [INFERRED]</span>"
        '<span class="legend-item"><span class="line-sample contradicts"></span> '
        "Dashed: Contradiction [CONTRADICTS]</span>"
        '<span class="legend-item"><span class="line-sample new-rel"></span> '
        "Bold: New since comparison [NEW]</span>"
        '<span class="legend-item"><span class="box-sample focus"></span> '
        "Double border: Focused node [FOCUS]</span>"
        '<span class="legend-item"><span class="box-sample stale"></span> '
        "Dashed box: Stale page &gt;90d [STALE]</span>"
        '<span class="legend-item"><span class="box-sample updated"></span> '
        "Teal box: Page edited since comparison [UPDATED]</span>"
        "</div>"
    )


def _focused_graph_view(store: _ReadOnlyStore, query: dict[str, list[str]], pending: int) -> tuple[int, str]:
    with store.connection() as conn:
        data = focused_graph_data(
            conn,
            project=(query.get("project") or [""])[0],
            focus=(query.get("focus") or [""])[0],
            depth=(query.get("depth") or [""])[0],
            kind=(query.get("kind") or ["all"])[0],
            harness=(query.get("harness") or [""])[0],
            since=(query.get("since") or [""])[0],
            confidence=(query.get("confidence") or ["all"])[0],
            changed_since=(query.get("changed_since") or [""])[0],
        )

    filters = data["filters"]
    filter_bar = _graph_filter_bar(filters, data["available_projects"], data["available_harnesses"])

    if data["status"] == "ambiguous":
        cand_items = "".join(
            f'<li><a href="{escape(_graph_url({**filters, "project": c["project_key"], "focus": ""}), quote=True)}">'
            f"{escape(c['label'])} (<code>{escape(c['project_key'])}</code>)</a></li>"
            for c in data["candidates"]
        )
        body = (
            "<h1>Focused knowledge graph</h1>"
            + filter_bar
            + '<div class="callout">'
            f"{_status_badge('warning')} {escape(data['message'])}"
            f"<ul>{cand_items}</ul></div>"
        )
        return 200, _layout("Focused graph", body, active_nav="graph", pending_review=pending)

    if data["status"] in {"not_found", "out_of_scope"}:
        status_code = 404 if data["status"] == "not_found" else 200
        body = (
            "<h1>Focused knowledge graph</h1>"
            + filter_bar
            + '<div class="callout">'
            f"{_status_badge('warning')} {escape(data['message'])}"
            "</div>"
        )
        return status_code, _layout("Focused graph", body, active_nav="graph", pending_review=pending)

    # Attach link-based recentering URLs preserving all active filters to every node (used by BOTH renderers + list!).
    nodes = [
        {**node, "href": _graph_url(filters, focus_override=node["path"])}
        for node in data["nodes"]
    ]
    edges = data["edges"]
    svg = _graph_svg(nodes, edges)

    truncation_banner = ""
    if data["truncated"]:
        truncation_banner = (
            '<div class="callout">'
            f'{_status_badge("warning")} Graph truncated at {MAX_FOCUSED_GRAPH_NODES} nodes '
            f"(showing {len(nodes)} of {data['total_candidates']} scoped candidates; "
            f"{data['omitted_count']} omitted). Narrow filters or recenter on a specific page."
            "</div>"
        )

    # Selected-node evidence details panel
    sel = data["selected_node"]
    if sel:
        inc_items = []
        for edge in sel["incident_edges"]:
            peer = edge["target_path"] if edge["source_path"] == sel["path"] else edge["source_path"]
            direction = "&rarr;" if edge["source_path"] == sel["path"] else "&larr;"
            peer_url = _graph_url(filters, focus_override=peer)
            inc_items.append(
                f"<li>{direction} <a href=\"{escape(peer_url, quote=True)}\">{escape(peer)}</a> "
                f'<span class="chip">{escape(edge["link_type"])}</span>'
                f"{_edge_confidence_badge(edge)} {_edge_date_html(edge)}</li>"
            )
        inc_html = (
            f"<h3>Scoped relationships ({len(inc_items)})</h3><ul class=\"plain-list\">{''.join(inc_items)}</ul>"
            if inc_items
            else '<p class="meta">No relationships match the current filters.</p>'
        )
        sel_html = (
            '<aside class="card" aria-label="Selected node evidence">'
            f"<h3>{escape(sel['title'])}</h3>"
            f'<p class="meta"><span class="chip">{escape(sel["node_kind"])}</span>'
            f"{_freshness_badge(sel['freshness'], sel.get('age_days'))}"
            f"<code>{escape(sel['path'])}</code> · v{sel['version']}</p>"
            + (f"<p>{escape(sel['summary'])}</p>" if sel.get("summary") else "")
            + f'<p class="actions">{_page_link(sel["path"], "Open full page")}</p>'
            + inc_html
            + _render_evidence_panel(sel["evidence"])
            + "</aside>"
        )
    else:
        sel_html = '<aside class="card"><p class="meta">No matching nodes to inspect.</p></aside>'

    # Accessible equivalent list (100% parity with SVG scope, zero JS)
    node_list_items = "".join(
        "<li>"
        f'<a href="{escape(n["href"], quote=True)}"><strong>{escape(n["title"])}</strong></a> '
        f'({"recenter" if not n.get("is_focus") else "focused"}) · '
        f'{_page_link(n["path"], "open page")} '
        f'<span class="chip">{escape(n["node_kind"])}</span>'
        f"{_freshness_badge(n['freshness'], n.get('age_days'))}"
        + (f'<span class="chip">{escape(n["runtime"])}</span>' if n.get("runtime") else "")
        + f'<span class="meta">{escape(n["path"])} · hop {n["distance"]}</span>'
        "</li>"
        for n in nodes
    )
    edge_list_items = "".join(
        "<li>"
        f'<a href="{escape(_graph_url(filters, focus_override=e["source_path"]), quote=True)}">'
        f"{escape(e['source_path'])}</a> &rarr; "
        f'<a href="{escape(_graph_url(filters, focus_override=e["target_path"]), quote=True)}">'
        f"{escape(e['target_path'])}</a> "
        f'<span class="chip">{escape(e["link_type"])}</span>'
        f"{_edge_confidence_badge(e)} {_edge_date_html(e)}"
        "</li>"
        for e in edges
    )
    list_html = (
        '<div class="two-col">'
        f'<div class="card"><h3>Scoped nodes ({len(nodes)})</h3>'
        + (f'<ul class="plain-list">{node_list_items}</ul>' if node_list_items else '<p class="meta">None.</p>')
        + "</div>"
        f'<div class="card"><h3>Scoped relationships ({len(edges)})</h3>'
        + (f'<ul class="plain-list">{edge_list_items}</ul>' if edge_list_items else '<p class="meta">None.</p>')
        + "</div></div>"
    )

    scope_desc = []
    if data["project"]:
        scope_desc.append(f"Project: {data['project']['label']} ({data['project']['project_key']})")
    if data["focus_path"]:
        scope_desc.append(f"Focus: {data['focus_path']} ({filters['depth']} hop{'s' if filters['depth'] != 1 else ''})")
    if filters.get("changed_since"):
        scope_desc.append(f"Comparing since {filters['changed_since']}")
    subtitle = " · ".join(scope_desc) if scope_desc else "Filtered view"

    body = (
        "<h1>Focused knowledge graph</h1>"
        f'<p class="meta">{escape(subtitle)} · {len(nodes)} nodes, {len(edges)} relationships</p>'
        + filter_bar
        + truncation_banner
        + _graph_legend()
        + '<div class="graph-split">'
        f'<div class="graph-canvas">{svg}</div>'
        f"{sel_html}"
        "</div>"
        + _section("Accessible graph list", len(nodes), list_html, section_id="graph-list")
    )
    return 200, _layout("Focused knowledge graph", body, active_nav="graph", pending_review=pending)


def _graph(store: _ReadOnlyStore, query: dict[str, list[str]] | None = None) -> tuple[int, str]:
    pending = _nav_pending_count(store)
    q = query or {}
    focus_keys = ("project", "focus", "depth", "kind", "harness", "since", "confidence", "changed_since")
    has_focus_or_filter = any((q.get(k) or [""])[0].strip() not in {"", "all"} for k in focus_keys)
    if has_focus_or_filter:
        return _focused_graph_view(store, q, pending)

    with store.connection() as conn:
        page_rows = conn.execute(
            "SELECT p.path, v.title, p.status, v.page_type FROM pages p "
            "JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive') ORDER BY p.path"
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT src.path, tgt.path, l.link_type, l.origin FROM links l "
            "JOIN pages src ON src.page_id = l.source_page_id "
            "JOIN pages tgt ON tgt.page_id = l.target_page_id "
            "WHERE src.status = 'active' AND tgt.status = 'active' "
            "AND src.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND tgt.path NOT LIKE '\\_meta/%' ESCAPE '\\'"
        ).fetchall()
        avail_projects = [p.to_dict() for p in list_projects(conn)]
        avail_harnesses = [h["runtime"] for h in harness_activity_summary(conn)]
    pages = [
        {"path": row[0], "title": row[1], "status": row[2], "page_type": row[3]}
        for row in page_rows
    ]
    edges = [
        {
            "source_path": row[0],
            "target_path": row[1],
            "link_type": row[2],
            "origin": row[3],
        }
        for row in edge_rows
    ]
    title_by_path = {page["path"]: page["title"] for page in pages}
    analysis = analyze_wiki_graph(pages, edges)
    subset_nodes, subset_edges = _select_graph_subset(pages, edges, analysis)
    svg = _graph_svg(subset_nodes, subset_edges)

    hubs = analysis["hub_pages"]
    bridges = analysis["bridge_pages"]
    communities = analysis["communities"]
    near_dups = analysis["near_duplicate_pages"]

    hub_cards = (
        "".join(
            '<article class="card">'
            f"<h3>{_page_link(hub['path'], hub['title'])}</h3>"
            f'<p class="meta"><span class="chip">degree {hub["degree"]}</span>'
            f'<span class="chip">betweenness {hub["betweenness"]:.3f}</span>'
            f'{escape(hub["path"])} · <a href="/graph?focus={quote(hub["path"])}">Focus</a></p></article>'
            for hub in hubs
        )
        or '<p class="meta">No connected hub pages yet.</p>'
    )
    bridge_cards = (
        "".join(
            '<article class="card">'
            f"<h3>{_page_link(bridge['path'], bridge['title'])}</h3>"
            f'<p class="meta"><span class="chip">betweenness {bridge["betweenness"]:.3f}</span>'
            f'<span class="chip">degree {bridge["degree"]}</span>'
            f'{escape(bridge["path"])} · <a href="/graph?focus={quote(bridge["path"])}">Focus</a></p></article>'
            for bridge in bridges
        )
        or '<p class="meta">No bridge pages detected yet.</p>'
    )
    cluster_cards = (
        "".join(
            '<article class="card">'
            f"<h3>{_page_link(cluster['hub_path'], cluster['hub_title'])}</h3>"
            f'<p class="meta"><span class="chip">{cluster["size"]} pages</span>'
            f'<span class="chip">cohesion {cluster["cohesion"]:.2f}</span></p>'
            '<ul class="members">'
            + "".join(
                f"<li>{_page_link(member, title_by_path.get(member, member))}</li>"
                for member in cluster["members"]
            )
            + "</ul></article>"
            for cluster in communities
        )
        or '<p class="meta">No topic clusters detected yet.</p>'
    )
    duplicate_cards = (
        "".join(
            '<article class="card">'
            f"<h3>{_page_link(dup['paths'][0], dup['titles'][0] or dup['paths'][0])} &harr; "
            f"{_page_link(dup['paths'][1], dup['titles'][1] or dup['paths'][1])}</h3>"
            f'<p class="meta"><span class="chip">similarity {dup["similarity"]:.2f}</span>'
            f"{escape(dup['paths'][0])} · {escape(dup['paths'][1])}</p></article>"
            for dup in near_dups
        )
        or '<p class="meta">No near-duplicate candidates found.</p>'
    )

    filter_bar = _graph_filter_bar({"depth": 1, "kind": "all", "confidence": "all"}, avail_projects, avail_harnesses)
    body = (
        f'<h1>Knowledge graph</h1><p class="meta">{len(pages)} active pages, '
        f"{len(edges)} links, {len(communities)} topic clusters</p>"
        + filter_bar
        + _section("Graph overview", len(subset_nodes), f'<div class="graph-canvas">{svg}</div>')
        + '<div class="grid">'
        + _section("Hub pages", len(hubs), f'<div class="cards">{hub_cards}</div>')
        + _section("Bridge pages", len(bridges), f'<div class="cards">{bridge_cards}</div>')
        + "</div>"
        + _section("Topic clusters", len(communities), f'<div class="cards">{cluster_cards}</div>')
        + _section(
            "Near-duplicate candidates",
            len(near_dups),
            f'<div class="cards">{duplicate_cards}</div>',
        )
    )
    return 200, _layout("Knowledge graph", body, active_nav="graph", pending_review=pending)


def route(database_path: str | Path, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
    """Return the status and HTML for one read-only GET request."""
    if path == "/health":
        return 200, _health(database_path, check_integrity="1" in query.get("integrity", []))
    store = _ReadOnlyStore(database_path)
    if path == "/":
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
    if path == "/graph":
        return _graph(store, query)
    if path == "/search":
        return 200, _search(store, query)
    if path.startswith("/page/"):
        return _page(store, path[len("/page/") :], query)
    return 404, _layout("Not found", "<h1>Not found</h1>")


def make_server(database_path: str | Path, *, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send_html(self, status: int, html: str) -> None:
            data = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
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
