from __future__ import annotations

from wikibricks.curation.graph_analysis import (
    _numeric_tokens_differ,
    analyze_wiki_graph,
)


def test_numeric_tokens_differ_guards_years_quarters_and_versions():
    assert _numeric_tokens_differ("Roadmap 2025", "Roadmap 2026") is True
    assert _numeric_tokens_differ("Budget Q3 Plan", "Budget Q4 Plan") is True
    assert _numeric_tokens_differ("API v1 Spec", "API v2 Spec") is True
    assert _numeric_tokens_differ("topics/mlflow-2.14", "topics/mlflow-3.0") is True
    assert _numeric_tokens_differ("Q3 2026 Review", "Q3 2026 Reviews") is False
    assert _numeric_tokens_differ("Lakebase Sync Guide", "Lakebase Sync Guides") is False


def test_analyze_wiki_graph_clusters_hubs_and_bridges():
    pages = [
        {"path": "topics/a-hub", "title": "Alpha Hub"},
        {"path": "topics/a-1", "title": "Alpha One"},
        {"path": "topics/a-2", "title": "Alpha Two"},
        {"path": "topics/b-hub", "title": "Beta Hub"},
        {"path": "topics/b-1", "title": "Beta One"},
        {"path": "topics/b-2", "title": "Beta Two"},
        {"path": "topics/bridge", "title": "Cross Bridge"},
        {"path": "_meta/index", "title": "Wiki Index"},
    ]
    edges = [
        # Cluster A (clique around a-hub)
        {"source_path": "topics/a-hub", "target_path": "topics/a-1", "origin": "manual"},
        {"source_path": "topics/a-hub", "target_path": "topics/a-2", "origin": "manual"},
        {"source_path": "topics/a-1", "target_path": "topics/a-2", "origin": "manual"},
        # Cluster B (clique around b-hub)
        {"source_path": "topics/b-hub", "target_path": "topics/b-1", "origin": "manual"},
        {"source_path": "topics/b-hub", "target_path": "topics/b-2", "origin": "manual"},
        {"source_path": "topics/b-1", "target_path": "topics/b-2", "origin": "manual"},
        # Bridge connecting cluster A and cluster B via weak mention edges
        {"source_path": "topics/a-hub", "target_path": "topics/bridge", "origin": "mention"},
        {"source_path": "topics/bridge", "target_path": "topics/b-hub", "origin": "mention"},
        # Meta edge should be ignored
        {"source_path": "_meta/index", "target_path": "topics/a-hub", "origin": "manual"},
    ]

    result = analyze_wiki_graph(pages, edges)

    assert result["community_count"] >= 2
    assert all(
        "_meta/index" not in community["members"]
        for community in result["communities"]
    )
    for community in result["communities"]:
        assert {"hub_path", "hub_title", "members", "cohesion"} <= set(community)
        assert community["hub_path"] in community["members"]
        assert 0.0 <= community["cohesion"] <= 1.0

    # a-hub and b-hub have highest degree (3)
    top_hub_paths = [hub["path"] for hub in result["hub_pages"][:2]]
    assert set(top_hub_paths) == {"topics/a-hub", "topics/b-hub"}

    # bridge node sits on every shortest path between Cluster A and Cluster B
    assert result["bridge_pages"][0]["path"] == "topics/bridge"
    assert result["bridge_pages"][0]["betweenness"] > 0.0


def test_analyze_wiki_graph_detects_near_duplicates_with_numeric_guard():
    pages = [
        {"path": "topics/lakebase-sync-guide", "title": "Lakebase Sync Guide"},
        {"path": "topics/lakebase-sync-guides", "title": "Lakebase Sync Guides"},
        {"path": "topics/roadmap-2025", "title": "Platform Roadmap 2025"},
        {"path": "topics/roadmap-2026", "title": "Platform Roadmap 2026"},
        {"path": "topics/review-q3", "title": "Architecture Review Q3"},
        {"path": "topics/review-q4", "title": "Architecture Review Q4"},
        {"path": "topics/api-v1", "title": "Gateway API v1 Reference"},
        {"path": "topics/api-v2", "title": "Gateway API v2 Reference"},
        {"path": "topics/unrelated", "title": "Totally Different Concept"},
    ]

    result = analyze_wiki_graph(pages, [])

    flagged = [tuple(item["paths"]) for item in result["near_duplicate_pages"]]
    assert ("topics/lakebase-sync-guide", "topics/lakebase-sync-guides") in flagged
    assert ("topics/roadmap-2025", "topics/roadmap-2026") not in flagged
    assert ("topics/review-q3", "topics/review-q4") not in flagged
    assert ("topics/api-v1", "topics/api-v2") not in flagged
    assert len(flagged) == 1
    assert result["near_duplicate_pages"][0]["similarity"] >= 0.72
