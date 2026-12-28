"""The data behind the browser's map: pages, links, groups, and the sessions of each topic."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from wikibricks.web_queries import _resolve_runtime

_MIN_GROUP_PAGES = 3
_RESOLUTION = 1.2  # Above 1 favours more, smaller groups.


def detect_groups(nodes: Sequence[str], links: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Assign each node to a group of densely linked nodes (Louvain method, deterministic)."""
    graph: dict[str, Counter[str]] = {node: Counter() for node in nodes}
    for source, target in links:
        if source != target:
            graph[source][target] = graph[target][source] = 1
    total = sum(sum(neighbours.values()) for neighbours in graph.values())
    group = {node: node for node in nodes}
    moved_any = bool(total)
    while moved_any:
        moved_any = False
        degree = {node: sum(neighbours.values()) for node, neighbours in graph.items()}
        home = {node: node for node in graph}
        weight = dict(degree)
        moved = True
        while moved:
            moved = False
            for node, neighbours in graph.items():
                current = home[node]
                weight[current] -= degree[node]
                shared: Counter[str] = Counter()
                for neighbour, count in neighbours.items():
                    if neighbour != node:
                        shared[home[neighbour]] += count
                gains = {
                    candidate: shared[candidate] - _RESOLUTION * degree[node] * weight[candidate] / total
                    for candidate in (current, *shared)
                }
                best = max(gains, key=gains.__getitem__)
                if gains[best] <= gains[current] + 1e-9:
                    best = current
                home[node] = best
                weight[best] += degree[node]
                if best != current:
                    moved = moved_any = True
        group = {node: home[parent] for node, parent in group.items()}
        merged: dict[str, Counter[str]] = {parent: Counter() for parent in graph if parent in set(home.values())}
        for node, neighbours in graph.items():
            for neighbour, count in neighbours.items():
                merged[home[node]][home[neighbour]] += count
        graph = merged
    return group


def map_data(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return every active page, the links between them, and every session with the page it is filed under."""
    pages = [
        {"path": path, "title": title, "type": page_type, "summary": summary or "", "updated": (updated or "")[:10]}
        for path, title, page_type, summary, updated in conn.execute(
            "SELECT p.path, v.title, v.page_type, json_extract(v.content, '$.summary'), p.updated_at FROM pages p "
            "JOIN page_versions v ON v.version_id = p.current_version_id "
            "WHERE p.status = 'active' AND p.path NOT LIKE '\\_meta/%' ESCAPE '\\' "
            "AND v.page_type NOT IN ('session', 'archive') ORDER BY p.path"
        )
    ]
    names = Counter(short_title(page["title"]) for page in pages)
    for page in pages:
        name = short_title(page["title"])
        page["label"] = name if names[name] == 1 else page["title"]
    index = {page["path"]: position for position, page in enumerate(pages)}
    kinds: dict[tuple[int, int], str] = {}
    for source, target, kind in conn.execute(
        "SELECT source.path, target.path, l.link_type FROM links l "
        "JOIN pages source ON source.page_id = l.source_page_id "
        "JOIN pages target ON target.page_id = l.target_page_id "
        "ORDER BY l.link_type = 'mentions', source.path, target.path, l.link_type"
    ):
        if source in index and target in index and source != target:
            pair = (index[source], index[target])
            if pair[::-1] not in kinds:
                kinds.setdefault(pair, kind)
    sessions = [
        {
            "page": index.get(page_path),
            "path": session_path,
            "title": title or "Untitled session",
            "harness": _resolve_runtime(harness, agent, json.loads(metadata or "{}")),
            "date": (date or "")[:10],
        }
        for page_path, session_path, title, harness, agent, metadata, date in conn.execute(
            "SELECT t.page_path, s.page_path, s.title, s.harness, s.agent, s.metadata, "
            "coalesce(s.source_updated_at, s.started_at, s.updated_at) AS active_at "
            "FROM sessions s LEFT JOIN session_topics t ON t.session_id = s.session_id "
            "ORDER BY active_at DESC, s.session_id"
        )
    ]

    weight = Counter(position for pair in kinds for position in pair for _ in range(2))
    weight.update(session["page"] for session in sessions if session["page"] is not None)
    member_of = detect_groups(
        [page["path"] for page in pages],
        [(pages[source]["path"], pages[target]["path"]) for source, target in kinds],
    )
    members: dict[str, list[int]] = {}
    for position, page in enumerate(pages):
        page["group"] = None
        members.setdefault(member_of[page["path"]], []).append(position)
    groups = []
    for positions in sorted(members.values(), key=lambda item: (-len(item), item[0])):
        if len(positions) < _MIN_GROUP_PAGES:
            continue
        hub = max(positions, key=lambda position: (weight[position], -position))
        for position in positions:
            pages[position]["group"] = len(groups)
        groups.append({"name": pages[hub]["label"], "hub": hub, "size": len(positions)})
    return {
        "pages": pages,
        "links": [[source, target, kind] for (source, target), kind in kinds.items()],
        "groups": groups,
        "sessions": sessions,
    }


def short_title(title: str) -> str:
    """Cut a page title before its explanation: "Contoso (living page): plan" becomes "Contoso"."""
    return title.split(": ")[0].split(" (")[0].strip() or title
