"""Pure-Python graph analytics for WikiBricks curation and indexing."""

from __future__ import annotations

import math
import re
from collections import defaultdict, deque
from collections.abc import Iterable
from typing import Any

_NUMERIC_TOKEN_RE = re.compile(r"(?:[qv]\d+(?:\.\d+)*|\d+(?:\.\d+)*)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NEAR_DUPLICATE_THRESHOLD = 0.72


def _numeric_tokens_differ(a: str, b: str) -> bool:
    """Return True when both texts contain numeric/version/quarter tokens that differ."""
    nums_a = set(_NUMERIC_TOKEN_RE.findall(a.casefold()))
    nums_b = set(_NUMERIC_TOKEN_RE.findall(b.casefold()))
    return bool(nums_a and nums_b and nums_a != nums_b)


def _shingles(text: str, k: int = 3) -> set[str]:
    normalized = _NON_ALNUM_RE.sub(" ", text.casefold()).strip()
    if not normalized:
        return set()
    if len(normalized) < k:
        return {normalized}
    return {normalized[idx : idx + k] for idx in range(len(normalized) - k + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _weighted_label_propagation(
    weighted_adj: dict[str, dict[str, float]],
    *,
    max_iterations: int = 30,
) -> dict[str, list[str]]:
    nodes = sorted(node for node, nbrs in weighted_adj.items() if nbrs)
    if not nodes:
        return {}
    weighted_degree = {node: sum(weighted_adj[node].values()) for node in nodes}
    labels = {node: node for node in nodes}

    for _ in range(max_iterations):
        changed = False
        for node in nodes:
            scores: dict[str, float] = defaultdict(float)
            for neighbor, weight in weighted_adj[node].items():
                scores[labels[neighbor]] += weight
            best_label = min(
                scores,
                key=lambda candidate: (
                    -scores[candidate],
                    -weighted_degree.get(candidate, 0.0),
                    candidate,
                ),
            )
            if best_label != labels[node]:
                labels[node] = best_label
                changed = True
        if not changed:
            break

    groups: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        groups[labels[node]].append(node)
    return {label: sorted(members) for label, members in groups.items()}


def _brandes_betweenness(neighbors: dict[str, set[str]]) -> dict[str, float]:
    nodes = sorted(neighbors)
    betweenness: dict[str, float] = {node: 0.0 for node in nodes}
    n = len(nodes)
    if n <= 2:
        return betweenness

    for source in nodes:
        if not neighbors[source]:
            continue
        stack: list[str] = []
        pred: dict[str, list[str]] = {node: [] for node in nodes}
        sigma: dict[str, int] = {node: 0 for node in nodes}
        sigma[source] = 1
        dist: dict[str, int] = {node: -1 for node in nodes}
        dist[source] = 0
        queue: deque[str] = deque([source])

        while queue:
            v = queue.popleft()
            stack.append(v)
            for w in sorted(neighbors[v]):
                if dist[w] < 0:
                    queue.append(w)
                    dist[w] = dist[v] + 1
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)

        delta: dict[str, float] = {node: 0.0 for node in nodes}
        while stack:
            w = stack.pop()
            for v in pred[w]:
                if sigma[w]:
                    delta[v] += (sigma[v] / sigma[w]) * (1.0 + delta[w])
            if w != source:
                betweenness[w] += delta[w]

    scale = float((n - 1) * (n - 2))
    if scale > 0.0 and math.isfinite(scale):
        for node in nodes:
            betweenness[node] /= scale
    return betweenness


def _near_duplicates(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(pages, key=lambda page: page["path"])
    title_shingles: list[set[str]] = []
    slug_shingles: list[set[str]] = []
    guard_keys: list[str] = []
    inverted: dict[str, list[int]] = defaultdict(list)

    for idx, page in enumerate(ordered):
        path = page["path"]
        title = str(page.get("title") or "")
        slug = path.rsplit("/", 1)[-1]
        t_sh = _shingles(title)
        s_sh = _shingles(slug)
        title_shingles.append(t_sh)
        slug_shingles.append(s_sh)
        guard_keys.append(f"{path} {title}")
        for shingle in t_sh | s_sh:
            inverted[shingle].append(idx)

    candidate_pairs: set[tuple[int, int]] = set()
    for postings in inverted.values():
        if len(postings) < 2:
            continue
        for pos, left in enumerate(postings):
            for right in postings[pos + 1 :]:
                candidate_pairs.add((left, right))

    duplicates: list[dict[str, Any]] = []
    for left, right in sorted(candidate_pairs):
        if _numeric_tokens_differ(guard_keys[left], guard_keys[right]):
            continue
        similarity = max(
            _jaccard(title_shingles[left], title_shingles[right]),
            _jaccard(slug_shingles[left], slug_shingles[right]),
        )
        if similarity >= _NEAR_DUPLICATE_THRESHOLD:
            p_left = ordered[left]
            p_right = ordered[right]
            duplicates.append(
                {
                    "paths": [p_left["path"], p_right["path"]],
                    "titles": [
                        str(p_left.get("title") or ""),
                        str(p_right.get("title") or ""),
                    ],
                    "similarity": round(similarity, 4),
                }
            )

    duplicates.sort(key=lambda item: (-item["similarity"], item["paths"]))
    return duplicates


def analyze_wiki_graph(
    pages: Iterable[dict[str, Any]],
    edges: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Compute communities, hubs, Brandes bridges, and near-duplicate pages."""
    active_pages: list[dict[str, Any]] = []
    page_by_path: dict[str, dict[str, Any]] = {}
    for page in pages:
        path = str(page.get("path") or "")
        if not path or path.startswith("_meta/"):
            continue
        if page.get("status") not in (None, "active"):
            continue
        if page.get("page_type") in {"session", "archive"}:
            continue
        if path in page_by_path:
            continue
        page_by_path[path] = page
        active_pages.append(page)

    neighbors: dict[str, set[str]] = {path: set() for path in page_by_path}
    weighted_adj: dict[str, dict[str, float]] = {path: {} for path in page_by_path}

    for edge in edges:
        src = str(edge.get("source_path") or "")
        tgt = str(edge.get("target_path") or "")
        if not src or not tgt or src == tgt:
            continue
        if src not in page_by_path or tgt not in page_by_path:
            continue
        weight = 0.5 if edge.get("origin") == "mention" else 1.0
        neighbors[src].add(tgt)
        neighbors[tgt].add(src)
        weighted_adj[src][tgt] = weighted_adj[src].get(tgt, 0.0) + weight
        weighted_adj[tgt][src] = weighted_adj[tgt].get(src, 0.0) + weight

    degree = {path: len(nbrs) for path, nbrs in neighbors.items()}
    weighted_degree = {path: sum(adj.values()) for path, adj in weighted_adj.items()}
    betweenness = _brandes_betweenness(neighbors)

    groups = _weighted_label_propagation(weighted_adj)
    communities: list[dict[str, Any]] = []
    for members in groups.values():
        member_set = set(members)
        hub_path = min(
            members,
            key=lambda p: (-degree[p], -weighted_degree[p], p),
        )
        internal_weight = 0.0
        total_weight = 0.0
        for u in members:
            for v, weight in weighted_adj[u].items():
                total_weight += weight
                if v in member_set:
                    internal_weight += weight
        cohesion = (internal_weight / total_weight) if total_weight > 0.0 else 0.0
        communities.append(
            {
                "hub_path": hub_path,
                "hub_title": str(page_by_path[hub_path].get("title") or hub_path),
                "members": members,
                "size": len(members),
                "cohesion": round(cohesion, 4),
            }
        )
    communities.sort(key=lambda item: (-item["size"], item["hub_path"]))

    connected_paths = [path for path in page_by_path if degree[path] > 0]
    hub_pages = [
        {
            "path": path,
            "title": str(page_by_path[path].get("title") or path),
            "degree": degree[path],
            "betweenness": round(betweenness[path], 6),
        }
        for path in sorted(
            connected_paths,
            key=lambda p: (-degree[p], -weighted_degree[p], p),
        )[:10]
    ]

    bridge_pages = [
        {
            "path": path,
            "title": str(page_by_path[path].get("title") or path),
            "betweenness": round(betweenness[path], 6),
            "degree": degree[path],
        }
        for path in sorted(
            (p for p in connected_paths if betweenness[p] > 0.0),
            key=lambda p: (-betweenness[p], -degree[p], p),
        )[:10]
    ]

    near_duplicate_pages = _near_duplicates(active_pages)
    node_metrics = {
        path: {
            "degree": degree[path],
            "betweenness": round(betweenness[path], 6),
        }
        for path in sorted(page_by_path)
    }

    return {
        "communities": communities,
        "community_count": len(communities),
        "hub_pages": hub_pages,
        "bridge_pages": bridge_pages,
        "near_duplicate_pages": near_duplicate_pages,
        "node_metrics": node_metrics,
    }
