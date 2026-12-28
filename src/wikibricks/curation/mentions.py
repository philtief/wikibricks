from __future__ import annotations

import json
import re
from typing import Any

from wikibricks.storage.content import edge_confidence

_PATH_BOUNDARY_BEFORE = r"(?<![\w/\-])"
_PATH_BOUNDARY_AFTER = r"(?![\w/\-])"
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")


def _strip_fenced_code(content_text: str) -> str:
    return _FENCED_CODE_RE.sub(" ", content_text)


def _extract_markdown_targets(content_text: str, active_paths: set[str]) -> set[str]:
    targets: set[str] = set()
    for match in _MARKDOWN_LINK_RE.finditer(content_text):
        raw = match.group(1).strip()
        raw = raw.split("#", 1)[0].split("?", 1)[0]
        if raw.startswith("/page/"):
            raw = raw[len("/page/") :]
        raw = raw.lstrip("./").lstrip("/")
        if raw in active_paths:
            targets.add(raw)
        elif raw.endswith(".md") and raw[:-3] in active_paths:
            targets.add(raw[:-3])
    return targets


def _mention_pattern(text: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(f"{_PATH_BOUNDARY_BEFORE}{re.escape(text)}{_PATH_BOUNDARY_AFTER}", flags)


def mention_edges(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive deterministic page-to-page links from active pages."""
    pages = [page for page in pages if not page["path"].startswith("_meta/")]
    ordered_pages = sorted(pages, key=lambda page: page["path"])
    active_paths = {page["path"] for page in ordered_pages}
    # Compile once per page: the pairs below outnumber the pattern cache of `re`.
    path_patterns = [_mention_pattern(page["path"]) for page in ordered_pages]
    titles = [str(page.get("title") or "") for page in ordered_pages]
    title_patterns = [
        _mention_pattern(title, re.IGNORECASE) if len(title) >= 6 else None for title in titles
    ]
    edges: list[dict[str, Any]] = []
    for source in ordered_pages:
        cleaned = _strip_fenced_code(str(source.get("content_text") or ""))
        markdown_targets = _extract_markdown_targets(cleaned, active_paths)
        for target, by_path, by_title in zip(ordered_pages, path_patterns, title_patterns):
            target_path = target["path"]
            if source["path"] == target_path:
                continue
            if target_path in markdown_targets:
                edges.append(
                    {
                        "source_path": source["path"],
                        "target_path": target_path,
                        "link_type": "mentions",
                        "origin": "extracted",
                        "confidence": 1.0,
                        "evidence": "markdown_link",
                    }
                )
                continue
            if by_path.search(cleaned):
                evidence = "path"
            elif by_title and by_title.search(cleaned):
                evidence = "title"
            else:
                continue
            edges.append(
                {
                    "source_path": source["path"],
                    "target_path": target_path,
                    "link_type": "mentions",
                    "origin": "mention",
                    "confidence": 0.65,
                    "evidence": evidence,
                }
            )
    return edges


def new_mention_edges(conn: Any) -> list[dict[str, Any]]:
    """Return mention edges that are new or strictly upgrade existing `mentions` links.

    Uses unparameterized SQL and positional rows so it runs on sqlite3 and psycopg.
    """
    rows = conn.execute(
        "SELECT p.path, v.title, v.content_text FROM pages p "
        "JOIN page_versions v ON v.version_id = p.current_version_id "
        "WHERE p.status = 'active'"
    ).fetchall()
    existing: dict[tuple[str, str], float] = {}
    for row in conn.execute(
        "SELECT source.path, target.path, l.origin, l.metadata FROM links l "
        "JOIN pages source ON source.page_id = l.source_page_id "
        "JOIN pages target ON target.page_id = l.target_page_id "
        "WHERE l.link_type = 'mentions'"
    ).fetchall():
        meta = json.loads(row[3]) if isinstance(row[3], str) else (row[3] or {})
        existing[(row[0], row[1])] = edge_confidence(str(row[2]), meta)
    edges = mention_edges(
        [{"path": row[0], "title": row[1], "content_text": row[2]} for row in rows]
    )
    result: list[dict[str, Any]] = []
    for edge in edges:
        key = (edge["source_path"], edge["target_path"])
        if key not in existing:
            result.append(edge)
        else:
            incoming_conf = edge_confidence(str(edge.get("origin") or "mention"), edge)
            if incoming_conf > existing[key]:
                result.append(edge)
    return result
