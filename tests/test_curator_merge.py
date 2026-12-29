from __future__ import annotations

from pathlib import Path
from uuid import UUID

from wikibricks.automation import apply_pending_runs
from wikibricks.curation import (
    build_manifest,
    create_patch,
    get_or_create_replica_id,
    review_group,
    store_manifest,
)
from wikibricks.storage.sqlite_store import SQLiteStore
from wikibricks_curator.merge import run_merge

BODY = "## Key points\n\n- Owner: data team\n\n## Status\n\nPilot runs."


def _suggest(store: SQLiteStore, base: dict, body: str, *, risk: str = "low", watermark: int = 1) -> dict:
    """Store a remote update of topics/plan written against `base`."""
    patch = create_patch(
        operation="update_page",
        path="topics/plan",
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        proposal={
            "title": "Plan", "page_type": "concept", "content": {"summary": "Card", "body": body},
            "content_text": body, "tags": [], "source_ids": [], "parent_id": None, "chunk_index": None,
        },
        evidence_ids=["archive-event:1"],
        reason="New fact.",
        risk_class=risk,
    )
    manifest = build_manifest(
        replica_id=get_or_create_replica_id(store), input_watermark=watermark, patches=[patch]
    )
    store_manifest(store, manifest)
    return {**patch, "run_id": manifest["run_id"]}


def _stale_store(tmp_path: Path, *suggestions: tuple[str, str]) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "memory.db")
    store.migrate()
    store.write_page("topics/plan", "Plan", {"summary": "Card", "body": BODY})
    base = store.current_page_state("topics/plan")
    store.write_page("topics/plan", "Plan", {"summary": "Card", "body": BODY + "\nLocal edit."})
    for number, (body, risk) in enumerate(suggestions, start=1):
        _suggest(store, base, body, risk=risk, watermark=number)
    apply_pending_runs(store, policy="safe")
    return store


def _body(store: SQLiteStore) -> str:
    return store.read_page("topics/plan")["content"]["body"]


def test_merge_adds_the_missing_facts_and_keeps_the_rest_of_the_page(tmp_path: Path):
    store = _stale_store(
        tmp_path, (BODY + "\nGo-live is 3 May 2026.", "low"), (BODY + "\nBudget: 40k.", "low")
    )
    requests: list[dict] = []

    def chat(_prompt: str, request: dict, _schema: dict) -> dict:
        requests.append(request)
        if len(requests) == 1:
            return {"summary": "Card", "edits": [{"old": "not on the page", "new": "x"}]}
        return {"summary": "Card", "edits": [
            {"old": "Pilot runs.", "new": "Pilot runs. Go-live is 3 May 2026."},
            {"old": "", "new": "Budget: 40k."},
        ]}

    assert _body(store) == BODY + "\nLocal edit."
    preview = run_merge(store.database_path, chat=chat, dry_run=True)
    assert preview["pages"][0]["status"] == "dry_run" and "+Budget: 40k." in preview["pages"][0]["diff"]
    assert _body(store) == BODY + "\nLocal edit."
    result = run_merge(store.database_path, chat=chat)

    assert [item["changes"].splitlines()[-1] for item in requests[0]["suggestions"]] == [
        "+Go-live is 3 May 2026.", "+Budget: 40k.",
    ]
    assert "old appears 0 times" in requests[1]["problems"][0]
    assert (result["errors"], result["pages"][0]["status"]) == (0, "applied")
    assert _body(store) == BODY.replace("runs.", "runs. Go-live is 3 May 2026.") + "\nLocal edit.\n\nBudget: 40k."
    calls = len(requests)
    assert run_merge(store.database_path, chat=chat)["pages"] == []
    assert len(requests) == calls


def test_merge_leaves_risky_suggestions_for_review(tmp_path: Path):
    store = _stale_store(tmp_path, (BODY + "\nLow fact.", "low"), (BODY + "\nRisky fact.", "medium"))

    def chat(_prompt: str, request: dict, _schema: dict) -> dict:
        fact = request["suggestions"][0]["changes"].splitlines()[-1][1:]
        return {"summary": "Card", "edits": [{"old": "", "new": fact}]}

    result = run_merge(store.database_path, chat=chat)

    assert result["pages"][0]["status"] == "review_required"
    assert _body(store).endswith("Low fact.") and "Risky" not in _body(store)


def test_merge_retries_a_failed_page_next_time_and_records_nothing_new(tmp_path: Path):
    store = _stale_store(tmp_path, (BODY + "\nKnown fact.", "low"))

    def broken(*_args) -> dict:
        raise RuntimeError("gateway down")

    failed = run_merge(store.database_path, chat=broken)
    assert (failed["errors"], failed["pages"][0]["error"]) == (1, "gateway down")
    nothing = run_merge(store.database_path, chat=lambda *_: {"summary": "Card", "edits": []})
    assert nothing["pages"][0]["status"] == "nothing_new"
    assert run_merge(store.database_path, chat=broken)["pages"] == []


def test_merge_ignores_a_suggestion_a_person_declined(tmp_path: Path):
    store = SQLiteStore(tmp_path / "memory.db")
    store.migrate()
    store.write_page("topics/plan", "Plan", {"summary": "Card", "body": BODY})
    patch = _suggest(store, store.current_page_state("topics/plan"), "Rewritten.", risk="medium")
    apply_pending_runs(store, policy="safe")
    group = (UUID(patch["run_id"]), UUID(patch["group_id"]))
    preview = review_group(store, *group)
    review_group(store, *group, action="keep-local", preview_id=preview["preview_id"])

    assert run_merge(store.database_path, chat=lambda *_: 1 / 0)["pages"] == []
