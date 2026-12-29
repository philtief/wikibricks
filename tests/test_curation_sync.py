from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from tests.conftest import create_archive_database
from wikibricks.cli import main as cli_main
from wikibricks.curation_sync import (
    apply_run,
    build_manifest,
    create_patch,
    get_or_create_replica_id,
    list_conflicts,
    plan_run,
    publish_manifest,
    pull_manifests,
    resolve_conflict,
)
from wikibricks.maintenance import curate_database
from wikibricks.postgres_store import PostgresStore
from wikibricks.remote.lakebase import pull_curation_patches, sync_to_archive
from wikibricks.storage.sqlite_store import SQLiteStore


def test_curation_package_supports_stable_public_imports():
    from wikibricks.curation import (
        apply_run,
        build_manifest,
        create_patch,
        get_or_create_replica_id,
        list_conflicts,
        plan_run,
        publish_manifest,
        pull_manifests,
        resolve_conflict,
        validate_manifest,
    )

    assert all(
        callable(operation)
        for operation in (
            apply_run,
            build_manifest,
            create_patch,
            get_or_create_replica_id,
            list_conflicts,
            plan_run,
            publish_manifest,
            pull_manifests,
            resolve_conflict,
            validate_manifest,
        )
    )


@pytest.fixture(scope="module")
def curation_remote_url(postgres_url: str) -> str:
    return create_archive_database(postgres_url, "wikibricks_curation_remote_test")


def _proposal(title: str, body: str, *, tags: list[str] | None = None) -> dict:
    return {
        "title": title,
        "page_type": "concept",
        "content": {"summary": title, "body": body},
        "content_text": f"{title} {body}",
        "tags": tags or [],
        "source_ids": ["session:test"],
        "parent_id": None,
        "chunk_index": None,
    }


def _reset(*stores: PostgresStore) -> None:
    for store in stores:
        store.migrate()
        store.clear_all()


def _publish_and_pull(
    local: PostgresStore,
    remote: PostgresStore,
    patches: list[dict],
    *,
    input_watermark: int = 1,
) -> dict:
    replica_id = get_or_create_replica_id(local)
    manifest = build_manifest(
        replica_id=replica_id,
        input_watermark=input_watermark,
        patches=patches,
    )
    assert publish_manifest(remote, manifest) is True
    assert publish_manifest(remote, manifest) is False
    assert pull_manifests(local, remote, replica_id=replica_id) == {
        "received_runs": 1,
        "received_patches": len(patches),
    }
    assert pull_manifests(local, remote, replica_id=replica_id) == {
        "received_runs": 0,
        "received_patches": 0,
    }
    return manifest


def test_remote_update_becomes_a_versioned_local_write_and_is_idempotent(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page(
        "topics/local-memory",
        "Local memory",
        {"summary": "Local memory", "body": "old"},
        source_ids=["session:test"],
    )
    base = local.current_page_state("topics/local-memory")
    patch = create_patch(
        operation="update_page",
        path="topics/local-memory",
        proposal=_proposal("Local memory", "curated remotely", tags=["curated"]),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Consolidate the archived evidence.",
    )
    manifest = _publish_and_pull(local, remote, [patch])

    planned = plan_run(local, UUID(manifest["run_id"]))
    applied = apply_run(local, UUID(manifest["run_id"]))
    repeated = apply_run(local, UUID(manifest["run_id"]))

    assert planned["counts"] == {"applicable": 1}
    assert applied["counts"] == {"applied": 1}
    assert repeated["counts"] == {"already_processed": 1}
    assert local.read_page("topics/local-memory")["content"]["body"] == "curated remotely"
    assert len(local.history("topics/local-memory")) == 2
    with local.connection() as conn:
        version = conn.execute(
            "SELECT created_by, curation_patch_id FROM page_versions "
            "WHERE version_id = (SELECT current_version_id FROM pages WHERE path = ?)",
            ("topics/local-memory",),
        ).fetchone()
        receipt_events = conn.execute(
            "SELECT count(*) FROM sync_outbox WHERE entity_kind = 'curation_receipt'"
        ).fetchone()[0]
    assert tuple(version) == ("remote-curator", patch["patch_id"])
    assert receipt_events == 1


def test_applied_page_hash_matches_the_exact_remote_proposal(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page(
        "topics/exact-proposal",
        "Exact proposal",
        {"summary": "Exact proposal", "body": "base"},
        tags=["llm:old-model"],
    )
    base = local.current_page_state("topics/exact-proposal")
    patch = create_patch(
        operation="update_page",
        path="topics/exact-proposal",
        proposal=_proposal("Exact proposal", "curated", tags=["curated"]),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Replace the full page state.",
    )
    manifest = _publish_and_pull(local, remote, [patch])

    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"applied": 1}
    current = local.current_page_state("topics/exact-proposal")
    assert current["tags"] == ["curated"]
    assert current["content_hash"] == patch["proposed_hash"]


def test_remote_link_patch_applies_once_with_remote_provenance(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "links.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page(
        "topics/source",
        "Source",
        {"summary": "Source", "body": "First concept."},
    )
    local.write_page(
        "topics/target",
        "Target",
        {"summary": "Target", "body": "Related concept."},
    )
    source = local.current_page_state("topics/source")
    patch = create_patch(
        operation="add_link",
        path="topics/source",
        proposal={"target_path": "topics/target", "link_type": "related"},
        base_version_id=source["version_id"],
        base_content_hash=source["content_hash"],
        evidence_ids=["archive-event:test"],
        reason="The pages cover related but distinct concepts.",
    )
    manifest = _publish_and_pull(local, remote, [patch])

    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"applied": 1}
    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {
        "already_processed": 1
    }
    assert local.graph_neighbors("topics/source") == [
        {
            "path": "topics/target",
            "title": "Target",
            "link_type": "related",
            "origin": "remote-curator",
            "metadata": {"curation_patch_id": patch["patch_id"]},
        }
    ]


def test_divergent_local_edit_creates_a_three_way_conflict_and_keep_local_receipt(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "conflict.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/conflict", "Conflict", {"summary": "Conflict", "body": "base"})
    base = local.current_page_state("topics/conflict")
    patch = create_patch(
        operation="update_page",
        path="topics/conflict",
        proposal=_proposal("Conflict", "remote edit"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:remote"],
        reason="Remote consolidation.",
    )
    manifest = _publish_and_pull(local, remote, [patch])
    local.write_page("topics/conflict", "Conflict", {"summary": "Conflict", "body": "local edit"})

    result = apply_run(local, UUID(manifest["run_id"]))
    conflicts = list_conflicts(local)

    assert result["counts"] == {"conflict": 1}
    assert local.read_page("topics/conflict")["content"]["body"] == "local edit"
    assert len(conflicts) == 1
    assert conflicts[0]["details"][0]["base_content_hash"] == base["content_hash"]
    assert conflicts[0]["details"][0]["local"]["content"]["body"] == "local edit"
    assert conflicts[0]["details"][0]["remote"]["content"]["body"] == "remote edit"

    resolved = resolve_conflict(
        local,
        UUID(manifest["run_id"]),
        UUID(patch["group_id"]),
        action="keep_local",
    )

    assert resolved["resolution"] == "keep_local"
    assert list_conflicts(local) == []
    assert local.read_page("topics/conflict")["content"]["body"] == "local edit"


def test_accept_remote_resolves_a_conflict_as_a_new_local_version(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "accept-remote.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/accepted", "Accepted", {"summary": "Accepted", "body": "base"})
    base = local.current_page_state("topics/accepted")
    patch = create_patch(
        operation="update_page",
        path="topics/accepted",
        proposal=_proposal("Accepted", "remote wins"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:remote"],
        reason="Use the reviewed remote text.",
    )
    manifest = _publish_and_pull(local, remote, [patch])
    local.write_page("topics/accepted", "Accepted", {"summary": "Accepted", "body": "local edit"})
    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"conflict": 1}

    resolved = resolve_conflict(
        local,
        UUID(manifest["run_id"]),
        UUID(patch["group_id"]),
        action="accept_remote",
    )

    assert resolved["resolution"] == "accept_remote"
    assert local.read_page("topics/accepted")["content"]["body"] == "remote wins"
    assert len(local.history("topics/accepted")) == 3


def test_duplicate_cleanup_group_updates_links_aliases_and_search_atomically(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "cleanup.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/canonical", "Canonical", {"summary": "Canonical", "body": "short"})
    local.write_page("topics/duplicate", "Duplicate", {"summary": "Duplicate", "body": "duplicate-only phrase"})
    local.write_page("topics/referrer", "Referrer", {"summary": "Referrer", "body": "links"})
    canonical = local.current_page_state("topics/canonical")
    duplicate = local.current_page_state("topics/duplicate")
    referrer = local.current_page_state("topics/referrer")
    with local.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO links (link_id, source_page_id, target_page_id, link_type, "
            "origin, metadata, created_at) VALUES (?, ?, ?, 'related', 'test', '{}', datetime('now'))",
            (str(uuid4()), referrer["page_id"], duplicate["page_id"]),
        )
    group_id = uuid4()
    patches = [
        create_patch(
            operation="update_page",
            path="topics/canonical",
            proposal=_proposal("Canonical", "short and duplicate-only phrase", tags=["curated"]),
            base_version_id=canonical["version_id"],
            base_content_hash=canonical["content_hash"],
            group_id=group_id,
            position=0,
            evidence_ids=["topics/duplicate"],
            reason="Merge duplicate evidence.",
            risk_class="high",
        ),
        create_patch(
            operation="retarget_links",
            path="topics/duplicate",
            proposal={"target_path": "topics/canonical"},
            base_version_id=duplicate["version_id"],
            base_content_hash=duplicate["content_hash"],
            group_id=group_id,
            position=1,
            evidence_ids=["topics/duplicate"],
            reason="Move duplicate links to the canonical page.",
            risk_class="high",
        ),
        create_patch(
            operation="add_alias",
            path="topics/duplicate",
            proposal={"target_path": "topics/canonical"},
            base_version_id=duplicate["version_id"],
            base_content_hash=duplicate["content_hash"],
            group_id=group_id,
            position=2,
            evidence_ids=["topics/duplicate"],
            reason="Preserve the old path.",
            risk_class="high",
        ),
        create_patch(
            operation="supersede_page",
            path="topics/duplicate",
            proposal={"target_path": "topics/canonical"},
            base_version_id=duplicate["version_id"],
            base_content_hash=duplicate["content_hash"],
            group_id=group_id,
            position=3,
            evidence_ids=["topics/duplicate"],
            reason="Hide the duplicate from active search.",
            risk_class="high",
        ),
    ]
    manifest = _publish_and_pull(local, remote, patches)

    safe = apply_run(local, UUID(manifest["run_id"]), policy="safe")
    applied = apply_run(local, UUID(manifest["run_id"]), policy="all")

    assert safe["counts"] == {"review_required": 1}
    assert applied["counts"] == {"applied": 1}
    assert local.read_page("topics/duplicate")["path"] == "topics/canonical"
    assert "topics/duplicate" not in {row["path"] for row in local.list_pages()}
    assert local.search("duplicate-only phrase")[0]["path"] == "topics/canonical"
    with local.connection() as conn:
        status = conn.execute(
            "SELECT status FROM pages WHERE path = 'topics/duplicate'"
        ).fetchone()[0]
        alias = conn.execute(
            "SELECT p.path FROM page_aliases a JOIN pages p ON p.page_id = a.target_page_id "
            "WHERE a.alias_path = 'topics/duplicate'"
        ).fetchone()[0]
        link_target = conn.execute(
            "SELECT p.path FROM links l JOIN pages p ON p.page_id = l.target_page_id "
            "WHERE l.source_page_id = ?",
            (referrer["page_id"],),
        ).fetchone()[0]
    assert status == "superseded"
    assert alias == "topics/canonical"
    assert link_target == "topics/canonical"
    maintenance = curate_database(local.database_path)
    assert "topics/duplicate" not in maintenance["orphan_pages"]
    assert all(
        "topics/duplicate" not in group["paths"]
        for group in maintenance["duplicate_page_groups"]
    )


def test_cleanup_group_rolls_back_when_one_participant_changed(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "rollback.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/canonical", "Canonical", {"summary": "Canonical", "body": "base"})
    local.write_page("topics/duplicate", "Duplicate", {"summary": "Duplicate", "body": "base"})
    canonical = local.current_page_state("topics/canonical")
    duplicate = local.current_page_state("topics/duplicate")
    group_id = uuid4()
    patches = [
        create_patch(
            operation="update_page",
            path="topics/canonical",
            proposal=_proposal("Canonical", "remote merge"),
            base_version_id=canonical["version_id"],
            base_content_hash=canonical["content_hash"],
            group_id=group_id,
            position=0,
            evidence_ids=["topics/duplicate"],
            reason="Merge duplicate.",
            risk_class="high",
        ),
        create_patch(
            operation="supersede_page",
            path="topics/duplicate",
            proposal={"target_path": "topics/canonical"},
            base_version_id=duplicate["version_id"],
            base_content_hash=duplicate["content_hash"],
            group_id=group_id,
            position=1,
            evidence_ids=["topics/duplicate"],
            reason="Supersede duplicate.",
            risk_class="high",
        ),
    ]
    manifest = _publish_and_pull(local, remote, patches)
    local.write_page("topics/duplicate", "Duplicate", {"summary": "Duplicate", "body": "new local fact"})

    result = apply_run(local, UUID(manifest["run_id"]), policy="all")

    assert result["counts"] == {"conflict": 1}
    assert local.read_page("topics/canonical")["content"]["body"] == "base"
    assert local.read_page("topics/duplicate")["content"]["body"] == "new local fact"


def test_failed_group_commit_is_retryable_without_partial_page_changes(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/retry", "Retry", {"summary": "Retry", "body": "base"})
    base = local.current_page_state("topics/retry")
    patch = create_patch(
        operation="update_page",
        path="topics/retry",
        proposal=_proposal("Retry", "applied once"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Crash recovery test.",
    )
    manifest = _publish_and_pull(local, remote, [patch])

    def fail(stage: str) -> None:
        if stage == "before_group_commit":
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        apply_run(local, UUID(manifest["run_id"]), failpoint=fail)
    assert local.read_page("topics/retry")["content"]["body"] == "base"
    assert len(local.history("topics/retry")) == 1

    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"applied": 1}
    assert len(local.history("topics/retry")) == 2


def test_manifest_hash_detects_tampering(tmp_path: Path):
    store = SQLiteStore(tmp_path / "local.db")
    store.migrate()
    replica_id = get_or_create_replica_id(store)
    patch = create_patch(
        operation="create_page",
        path="topics/tampered",
        proposal=_proposal("Tampered", "original"),
        evidence_ids=["session:test"],
        reason="Create a curated page.",
    )
    manifest = build_manifest(replica_id=replica_id, input_watermark=1, patches=[patch])
    manifest["patches"][0]["proposal"]["content"]["body"] = "tampered"

    with pytest.raises(ValueError, match="manifest hash"):
        publish_manifest(store, manifest)


def test_cleanup_operations_cannot_bypass_high_risk_review():
    with pytest.raises(ValueError, match="high risk"):
        create_patch(
            operation="supersede_page",
            path="topics/duplicate",
            proposal={"target_path": "topics/canonical"},
            base_version_id=uuid4(),
            base_content_hash="a" * 64,
            evidence_ids=["topics/duplicate"],
            reason="Attempt unsafe cleanup.",
            risk_class="low",
        )


def test_applied_patch_receipt_returns_through_the_normal_archive_outbox(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/receipt", "Receipt", {"summary": "Receipt", "body": "base"})
    base = local.current_page_state("topics/receipt")
    patch = create_patch(
        operation="update_page",
        path="topics/receipt",
        proposal=_proposal("Receipt", "curated"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Verify the return receipt.",
    )
    manifest = _publish_and_pull(local, remote, [patch])
    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"applied": 1}

    result = sync_to_archive(local, curation_remote_url, limit=100)

    assert result["acknowledged"] == 3
    with remote.connection() as conn:
        kinds = dict(
            conn.execute(
                "SELECT entity_kind, count(*) FROM archive_events GROUP BY entity_kind"
            ).fetchall()
        )
        receipt = conn.execute(
            "SELECT payload FROM archive_events WHERE entity_kind = 'curation_receipt'"
        ).fetchone()[0]
    assert kinds == {"curation_receipt": 1, "page_version": 2}
    assert receipt["patch_id"] == patch["patch_id"]
    assert receipt["status"] == "applied"


def test_explicit_pull_and_local_cli_plan_apply_without_a_remote_dependency_during_apply(
    tmp_path: Path,
    curation_remote_url: str,
    capsys: pytest.CaptureFixture[str],
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/cli", "CLI", {"summary": "CLI", "body": "base"})
    base = local.current_page_state("topics/cli")
    replica_id = get_or_create_replica_id(local)
    patch = create_patch(
        operation="update_page",
        path="topics/cli",
        proposal=_proposal("CLI", "pulled and applied locally"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Exercise the harness-neutral CLI.",
    )
    manifest = build_manifest(replica_id=replica_id, input_watermark=1, patches=[patch])
    publish_manifest(remote, manifest)

    assert pull_curation_patches(local, curation_remote_url) == {
        "received_runs": 1,
        "received_patches": 1,
    }
    assert cli_main(
        ["--database-path", str(tmp_path / "local.db"), "sync", "plan", manifest["run_id"]]
    ) == 0
    planned = capsys.readouterr().out
    assert '"applicable": 1' in planned

    assert cli_main(
        [
            "--database-path",
            str(tmp_path / "local.db"),
            "sync",
            "apply",
            manifest["run_id"],
            "--policy",
            "safe",
        ]
    ) == 0
    applied = capsys.readouterr().out
    assert '"applied": 1' in applied
    assert local.read_page("topics/cli")["content"]["body"] == "pulled and applied locally"


def test_create_patch_never_overwrites_an_existing_local_page(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    replica_id = get_or_create_replica_id(local)
    patch = create_patch(
        operation="create_page",
        path="topics/remote-only",
        proposal=_proposal("Remote only", "created from archived evidence"),
        evidence_ids=["session:test"],
        reason="Create a missing curated topic.",
    )
    manifest = build_manifest(replica_id=replica_id, input_watermark=1, patches=[patch])
    publish_manifest(remote, manifest)
    pull_manifests(local, remote, replica_id=replica_id)
    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"applied": 1}

    conflicting = create_patch(
        operation="create_page",
        path="topics/remote-only",
        proposal=_proposal("Remote only", "different remote page"),
        evidence_ids=["session:other"],
        reason="A stale curator still believes the path is absent.",
    )
    second = build_manifest(replica_id=replica_id, input_watermark=2, patches=[conflicting])
    publish_manifest(remote, second)
    pull_manifests(local, remote, replica_id=replica_id)

    assert apply_run(local, UUID(second["run_id"]))["counts"] == {"conflict": 1}
    assert local.read_page("topics/remote-only")["content"]["body"] == "created from archived evidence"


def test_merged_resolution_records_the_existing_local_merge_after_a_defer(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/merged", "Merged", {"summary": "Merged", "body": "base"})
    base = local.current_page_state("topics/merged")
    patch = create_patch(
        operation="update_page",
        path="topics/merged",
        proposal=_proposal("Merged", "remote contribution"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:remote"],
        reason="Merge remote evidence.",
    )
    manifest = _publish_and_pull(local, remote, [patch])
    local.write_page("topics/merged", "Merged", {"summary": "Merged", "body": "local contribution"})
    assert apply_run(local, UUID(manifest["run_id"]))["counts"] == {"conflict": 1}
    assert resolve_conflict(
        local,
        UUID(manifest["run_id"]),
        UUID(patch["group_id"]),
        action="defer",
    )["resolution"] == "deferred"
    assert len(list_conflicts(local)) == 1

    local.write_page(
        "topics/merged",
        "Merged",
        {"summary": "Merged", "body": "local contribution and remote contribution"},
    )
    resolved = resolve_conflict(
        local,
        UUID(manifest["run_id"]),
        UUID(patch["group_id"]),
        action="merged",
    )

    assert resolved["resolution"] == "merged"
    assert list_conflicts(local) == []
    assert local.read_page("topics/merged")["content"]["body"] == (
        "local contribution and remote contribution"
    )


def test_concurrent_apply_creates_only_one_page_version_and_one_receipt(
    tmp_path: Path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/concurrent", "Concurrent", {"summary": "Concurrent", "body": "base"})
    base = local.current_page_state("topics/concurrent")
    patch = create_patch(
        operation="update_page",
        path="topics/concurrent",
        proposal=_proposal("Concurrent", "one update"),
        base_version_id=base["version_id"],
        base_content_hash=base["content_hash"],
        evidence_ids=["session:test"],
        reason="Verify serialized patch application.",
    )
    manifest = _publish_and_pull(local, remote, [patch])
    run_id = UUID(manifest["run_id"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: apply_run(SQLiteStore(tmp_path / "local.db"), run_id), range(2)))

    assert {next(iter(result["counts"])) for result in results} == {"applied", "already_processed"}
    assert len(local.history("topics/concurrent")) == 2
    with local.connection() as conn:
        assert conn.execute("SELECT count(*) FROM curation_receipts").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("operation", "proposal", "risk_class"),
    [
        ("add_link", {"target_path": "topics/same", "link_type": "related"}, "low"),
        ("retarget_links", {"target_path": "topics/same"}, "high"),
        ("add_alias", {"target_path": "topics/same"}, "high"),
        ("supersede_page", {"target_path": "topics/same"}, "high"),
    ],
)
def test_self_targeting_patches_are_rejected_in_protocol_and_application(
    tmp_path,
    operation: str,
    proposal: dict,
    risk_class: str,
):
    from wikibricks.curation.application import _apply_patch
    from wikibricks.curation.protocol import _validate_patch, content_hash

    with pytest.raises(ValueError, match="target_path"):
        create_patch(
            operation=operation,
            path="topics/same",
            proposal=proposal,
            base_version_id=uuid4(),
            base_content_hash="a" * 64,
            evidence_ids=["topics/same"],
            reason="Self-target must fail.",
            risk_class=risk_class,
        )

    raw_patch = {
        "patch_id": str(uuid4()),
        "group_id": str(uuid4()),
        "position": 0,
        "operation": operation,
        "path": "topics/same",
        "base_version_id": str(uuid4()),
        "base_content_hash": "a" * 64,
        "proposal": proposal,
        "proposed_hash": content_hash(proposal),
        "evidence_ids": ["topics/same"],
        "reason": "Self-target must fail.",
        "risk_class": risk_class,
    }
    with pytest.raises(ValueError, match="target_path"):
        _validate_patch(raw_patch)

    store = SQLiteStore(tmp_path / "self-target.db")
    store.migrate()
    store.write_page("topics/same", "Same", {"summary": "s", "body": "b"})
    with store.connection(write=True) as conn:
        with pytest.raises(ValueError, match="target_path"):
            _apply_patch(store, conn, raw_patch, force=True, created_by="test")


def test_chained_supersede_retargets_existing_aliases(
    tmp_path,
    curation_remote_url: str,
):
    local = SQLiteStore(tmp_path / "chained.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/a", "A", {"summary": "A", "body": "a"})
    local.write_page("topics/b", "B", {"summary": "B", "body": "b"})
    local.write_page("topics/c", "C", {"summary": "C", "body": "c"})

    # First merge: A -> B
    state_a = local.current_page_state("topics/a")
    group_ab = uuid4()
    manifest_ab = _publish_and_pull(
        local,
        remote,
        [
            create_patch(
                operation="add_alias",
                path="topics/a",
                proposal={"target_path": "topics/b"},
                base_version_id=state_a["version_id"],
                base_content_hash=state_a["content_hash"],
                group_id=group_ab,
                position=0,
                evidence_ids=["topics/a"],
                reason="Alias A -> B.",
                risk_class="high",
            ),
            create_patch(
                operation="supersede_page",
                path="topics/a",
                proposal={"target_path": "topics/b"},
                base_version_id=state_a["version_id"],
                base_content_hash=state_a["content_hash"],
                group_id=group_ab,
                position=1,
                evidence_ids=["topics/a"],
                reason="Supersede A -> B.",
                risk_class="high",
            ),
        ],
        input_watermark=1,
    )
    assert apply_run(local, UUID(manifest_ab["run_id"]), policy="all")["counts"] == {"applied": 1}
    assert local.read_page("topics/a")["path"] == "topics/b"

    # Second merge: B -> C; existing alias for A must retarget to C.
    state_b = local.current_page_state("topics/b")
    group_bc = uuid4()
    manifest_bc = _publish_and_pull(
        local,
        remote,
        [
            create_patch(
                operation="add_alias",
                path="topics/b",
                proposal={"target_path": "topics/c"},
                base_version_id=state_b["version_id"],
                base_content_hash=state_b["content_hash"],
                group_id=group_bc,
                position=0,
                evidence_ids=["topics/b"],
                reason="Alias B -> C.",
                risk_class="high",
            ),
            create_patch(
                operation="supersede_page",
                path="topics/b",
                proposal={"target_path": "topics/c"},
                base_version_id=state_b["version_id"],
                base_content_hash=state_b["content_hash"],
                group_id=group_bc,
                position=1,
                evidence_ids=["topics/b"],
                reason="Supersede B -> C.",
                risk_class="high",
            ),
        ],
        input_watermark=2,
    )
    assert apply_run(local, UUID(manifest_bc["run_id"]), policy="all")["counts"] == {"applied": 1}
    assert local.read_page("topics/b")["path"] == "topics/c"
    assert local.read_page("topics/a")["path"] == "topics/c"


def test_preflight_rejects_forced_update_on_superseded_page_and_allows_intragroup_create(
    tmp_path,
    curation_remote_url: str,
):
    from wikibricks.curation.planning import preflight_group

    local = SQLiteStore(tmp_path / "preflight.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    local.write_page("topics/old", "Old", {"summary": "Old", "body": "old"})
    state_old = local.current_page_state("topics/old")

    # 1. Multi-patch group where patch 0 creates topics/new and patches 1-3 target topics/new.
    group_id = uuid4()
    patches = [
        create_patch(
            operation="create_page",
            path="topics/new",
            proposal=_proposal("New", "consolidated"),
            group_id=group_id,
            position=0,
            evidence_ids=["topics/old"],
            reason="Create new canonical page.",
            risk_class="high",
        ),
        create_patch(
            operation="retarget_links",
            path="topics/old",
            proposal={"target_path": "topics/new"},
            base_version_id=state_old["version_id"],
            base_content_hash=state_old["content_hash"],
            group_id=group_id,
            position=1,
            evidence_ids=["topics/old"],
            reason="Retarget links to newly created page.",
            risk_class="high",
        ),
        create_patch(
            operation="add_alias",
            path="topics/old",
            proposal={"target_path": "topics/new"},
            base_version_id=state_old["version_id"],
            base_content_hash=state_old["content_hash"],
            group_id=group_id,
            position=2,
            evidence_ids=["topics/old"],
            reason="Alias old page to newly created page.",
            risk_class="high",
        ),
        create_patch(
            operation="supersede_page",
            path="topics/old",
            proposal={"target_path": "topics/new"},
            base_version_id=state_old["version_id"],
            base_content_hash=state_old["content_hash"],
            group_id=group_id,
            position=3,
            evidence_ids=["topics/old"],
            reason="Supersede old page by newly created page.",
            risk_class="high",
        ),
    ]
    manifest = _publish_and_pull(local, remote, patches, input_watermark=1)
    assert plan_run(local, UUID(manifest["run_id"]), policy="all")["counts"] == {"applicable": 1}
    assert apply_run(local, UUID(manifest["run_id"]), policy="all")["counts"] == {"applied": 1}
    assert local.read_page("topics/old")["path"] == "topics/new"

    # 2. Forced update_page against a superseded page must be a conflict, not applicable/crash.
    update_superseded = create_patch(
        operation="update_page",
        path="topics/old",
        proposal=_proposal("Old", "forced edit"),
        base_version_id=state_old["version_id"],
        base_content_hash=state_old["content_hash"],
        evidence_ids=["topics/old"],
        reason="Stale update on superseded page.",
    )
    with local.connection() as conn:
        statuses, conflicts = preflight_group(
            conn,
            [update_superseded],
            force=True,
        )
    assert statuses == ["conflict"]
    assert len(conflicts) == 1
    assert conflicts[0]["reason"] == "target page is not active"


def test_single_group_review_safety_concurrent_edit_replay_defer_and_run_completion(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    from wikibricks import mcp_server
    from wikibricks.browse import route
    from wikibricks.curation import (
        ReviewPreviewError,
        preview_group,
        review_group,
        store_manifest,
    )

    local = SQLiteStore(tmp_path / "review.db")
    local.migrate()
    local.write_page("topics/one", "Topic One", {"summary": "v1 one", "body": "Initial body one."})
    local.write_page("topics/two", "Topic Two", {"summary": "v1 two", "body": "Initial body two."})
    s1 = local.current_page_state("topics/one")
    s2 = local.current_page_state("topics/two")
    assert s1 and s2

    g1 = uuid4()
    g2 = uuid4()
    g3_dep = uuid4()
    replica_id = get_or_create_replica_id(local)
    manifest = build_manifest(
        replica_id=replica_id,
        input_watermark=1,
        patches=[
            create_patch(
                operation="update_page",
                path="topics/one",
                proposal=_proposal("Topic One", "Updated body one <script>x</script>."),
                base_version_id=s1["version_id"],
                base_content_hash=s1["content_hash"],
                group_id=g1,
                position=0,
                evidence_ids=["session:ev-1"],
                reason="Refine topic one",
                risk_class="medium",
            ),
            create_patch(
                operation="add_link",
                path="topics/one",
                proposal={"target_path": "topics/two", "link_type": "supports"},
                base_version_id=s1["version_id"],
                base_content_hash=s1["content_hash"],
                group_id=g1,
                position=1,
                evidence_ids=["session:ev-1"],
                reason="Link one to two",
                risk_class="medium",
            ),
            create_patch(
                operation="update_page",
                path="topics/two",
                proposal=_proposal("Topic Two", "Updated body two."),
                base_version_id=s2["version_id"],
                base_content_hash=s2["content_hash"],
                group_id=g2,
                position=0,
                evidence_ids=["session:ev-2"],
                reason="Refine topic two",
                risk_class="high",
            ),
            # Incomplete dependency: links to missing target page
            create_patch(
                operation="add_link",
                path="topics/two",
                proposal={"target_path": "topics/missing-target", "link_type": "related"},
                base_version_id=s2["version_id"],
                base_content_hash=s2["content_hash"],
                group_id=g3_dep,
                position=0,
                evidence_ids=["session:ev-3"],
                reason="Dependent link with missing target",
                risk_class="medium",
            ),
        ],
    )
    store_manifest(local, manifest)
    run_id = UUID(manifest["run_id"])

    # 1. Read-only preview matches browser /review (escaped diff + structural change + separate stale section)
    p1 = preview_group(local, run_id, g1)
    p2 = preview_group(local, run_id, g2)
    p3 = preview_group(local, run_id, g3_dep)
    assert p1["state"] == "review_ready" and p1["can_approve"] is True
    assert p2["state"] == "review_ready"
    assert p3["state"] == "stale" and p3["is_stale_or_conflicting"] is True
    assert "canonical target is missing or inactive" in p3["conflict_reasons"]

    st_rev, html_rev = route(local.database_path, "/review", {})
    assert st_rev == 200
    assert p1["preview_id"] in html_rev
    assert p2["preview_id"] in html_rev
    assert p3["preview_id"] in html_rev
    assert "&lt;script&gt;x&lt;/script&gt;" in html_rev and "<script>x</script>" not in html_rev
    assert "[STRUCTURAL CHANGE]" in html_rev
    assert "Add link [supports]: topics/one -&gt; topics/two" in html_rev
    assert "Ready for review" in html_rev
    assert "Stale &amp; conflicting proposals" in html_rev
    assert "--policy all" not in html_rev
    assert "--force" not in html_rev

    # MCP _meta/curation-review recommends single-group review, NOT whole-run apply --policy all
    monkeypatch.setenv("WIKIBRICKS_DATABASE_PATH", str(local.database_path))
    tools = mcp_server._build_tools()
    idx_pages = mcp_server.dispatch_tool("wiki_index", {}, tools=tools)
    rev_meta = [p for p in idx_pages if p["path"] == "_meta/curation-review"][0]
    assert "wikibricks sync review" in rev_meta["summary"]
    assert "--policy all" not in rev_meta["summary"]

    # 2. Mismatched preview_id is rejected on defer & approve; valid defer writes nothing
    with pytest.raises(ReviewPreviewError) as bad_defer:
        review_group(local, run_id, g1, action="defer", preview_id="deadbeef" * 3)
    assert bad_defer.value.code == "preview_changed"

    outbox_before = local.outbox_count()
    deferred = review_group(local, run_id, g1, action="defer", preview_id=p1["preview_id"])
    assert deferred["status"] == "deferred"
    assert local.outbox_count() == outbox_before
    assert local.read_page("topics/one")["version"] == 1

    # 3. Rollback before commit leaves ZERO partial receipts or outbox events
    with pytest.raises(RuntimeError, match="boom"):
        review_group(
            local,
            run_id,
            g1,
            action="approve",
            preview_id=p1["preview_id"],
            failpoint=lambda _s: (_ for _ in ()).throw(RuntimeError("boom")),
        )
    assert local.read_page("topics/one")["version"] == 1
    assert local.outbox_count() == outbox_before

    # 4. Approving group 1 applies ONLY group 1; sibling group 2 stays pending; run applied_at stays NULL
    approved = review_group(local, run_id, g1, action="approve", preview_id=p1["preview_id"])
    assert approved["status"] == "applied" and approved["replayed"] is False
    assert local.read_page("topics/one")["version"] == 2
    assert local.read_page("topics/two")["version"] == 1  # Sibling untouched!
    with local.connection() as conn:
        applied_at = conn.execute(
            "SELECT applied_at FROM curation_runs WHERE run_id = ?", (str(run_id),)
        ).fetchone()[0]
    assert applied_at is None

    # 5. Repeated approval of group 1 is an idempotent replay (NO duplicate receipts or outbox events!)
    outbox_after_g1 = local.outbox_count()
    replayed = review_group(local, run_id, g1, action="approve", preview_id=p1["preview_id"])
    assert replayed["status"] == "already_processed" and replayed["replayed"] is True
    assert local.outbox_count() == outbox_after_g1

    # 6. Incomplete dependency group 3 cannot be approved even with valid preview_id
    with pytest.raises(ReviewPreviewError) as dep_err:
        review_group(local, run_id, g3_dep, action="approve", preview_id=p3["preview_id"])
    assert dep_err.value.code == "conflict"

    # 7. Concurrent local edit to topics/two invalidates group 2's preview_id!
    local.write_page("topics/two", "Topic Two", {"summary": "Local concurrent edit", "body": "User edit!"})
    with pytest.raises(ReviewPreviewError) as stale_err:
        review_group(local, run_id, g2, action="approve", preview_id=p2["preview_id"])
    assert stale_err.value.code == "preview_changed"

    # Fresh preview reflects stale state and new preview_id; approve still blocked, keep-local succeeds!
    p2_fresh = preview_group(local, run_id, g2)
    assert p2_fresh["preview_id"] != p2["preview_id"]
    assert p2_fresh["state"] == "stale"
    with pytest.raises(ReviewPreviewError) as still_conflict:
        review_group(local, run_id, g2, action="approve", preview_id=p2_fresh["preview_id"])
    assert still_conflict.value.code == "conflict"

    kept = review_group(local, run_id, g2, action="keep-local", preview_id=p2_fresh["preview_id"])
    assert kept["status"] == "kept_local" and kept["replayed"] is False
    assert local.read_page("topics/two")["content"]["body"] == "User edit!"
    # Replaying keep-local is idempotent
    outbox_after_g2 = local.outbox_count()
    assert review_group(local, run_id, g2, action="keep-local", preview_id=p2_fresh["preview_id"])["replayed"] is True
    assert local.outbox_count() == outbox_after_g2

    # Keep-local on group 3 finishes the run -> applied_at is now set!
    p3_fresh = preview_group(local, run_id, g3_dep)
    review_group(local, run_id, g3_dep, action="keep-local", preview_id=p3_fresh["preview_id"])
    with local.connection() as conn:
        applied_at_done = conn.execute(
            "SELECT applied_at FROM curation_runs WHERE run_id = ?", (str(run_id),)
        ).fetchone()[0]
    assert applied_at_done is not None


def test_single_group_review_partial_receipts_resolved_conflict_and_cli_confirmation(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import json

    from wikibricks import cli
    from wikibricks.curation import ReviewPreviewError, preview_group, review_group, store_manifest

    local = SQLiteStore(tmp_path / "cli_review.db")
    local.migrate()
    local.write_page("topics/a", "A", {"summary": "v1", "body": "v1"})
    local.write_page("topics/b", "B", {"summary": "v1", "body": "v1"})
    sa = local.current_page_state("topics/a")
    sb = local.current_page_state("topics/b")
    assert sa and sb

    g_cli = uuid4()
    g_partial = uuid4()
    g_resolved = uuid4()
    manifest = build_manifest(
        replica_id=get_or_create_replica_id(local),
        input_watermark=2,
        patches=[
            create_patch(
                operation="update_page",
                path="topics/a",
                proposal=_proposal("A", "CLI approved body"),
                base_version_id=sa["version_id"],
                base_content_hash=sa["content_hash"],
                group_id=g_cli,
                position=0,
                evidence_ids=["session:c1"],
                reason="Update A",
                risk_class="medium",
            ),
            create_patch(
                operation="update_page",
                path="topics/b",
                proposal=_proposal("B", "Partial 1"),
                base_version_id=sb["version_id"],
                base_content_hash=sb["content_hash"],
                group_id=g_partial,
                position=0,
                evidence_ids=["session:c2"],
                reason="Partial group p1",
                risk_class="medium",
            ),
            create_patch(
                operation="add_link",
                path="topics/b",
                proposal={"target_path": "topics/a", "link_type": "related"},
                base_version_id=sb["version_id"],
                base_content_hash=sb["content_hash"],
                group_id=g_partial,
                position=1,
                evidence_ids=["session:c2"],
                reason="Partial group p2",
                risk_class="medium",
            ),
            create_patch(
                operation="update_page",
                path="topics/b",
                proposal=_proposal("B", "Already resolved conflict"),
                base_version_id=sb["version_id"],
                base_content_hash=sb["content_hash"],
                group_id=g_resolved,
                position=0,
                evidence_ids=["session:c3"],
                reason="Resolved conflict group",
                risk_class="medium",
            ),
        ],
    )
    store_manifest(local, manifest)
    run_id = UUID(manifest["run_id"])

    # Simulate partial receipt on g_partial + already-resolved conflict row on g_resolved
    first_partial_patch_id = [p["patch_id"] for p in manifest["patches"] if p["group_id"] == str(g_partial)][0]
    with local.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO curation_receipts(patch_id, run_id, status, details, applied_at) "
            "VALUES (?, ?, 'applied', '{}', '2026-12-20T00:00:00+00:00')",
            (first_partial_patch_id, str(run_id)),
        )
        conn.execute(
            "INSERT INTO curation_conflicts(conflict_id, run_id, group_id, status, resolution, details) "
            "VALUES (?, ?, ?, 'resolved', 'keep_local', '[]')",
            (str(uuid4()), str(run_id), str(g_resolved)),
        )

    assert preview_group(local, run_id, g_partial)["state"] == "partial_receipts"
    with pytest.raises(ReviewPreviewError) as part_err:
        review_group(local, run_id, g_partial, action="approve", preview_id="any")
    assert part_err.value.code == "partial_receipts"

    with pytest.raises(ReviewPreviewError) as res_err:
        review_group(local, run_id, g_resolved, action="keep-local", preview_id="any")
    assert res_err.value.code == "already_resolved"

    # CLI: preview works read-only and outputs JSON preview_id
    rc = cli_main(
        ["--database-path", str(local.database_path), "sync", "review", str(run_id), str(g_cli), "--json"]
    )
    assert rc == 0
    cli_preview = json.loads(capsys.readouterr().out)
    assert cli_preview["preview_id"] == preview_group(local, run_id, g_cli)["preview_id"]

    # CLI: --action without --preview-id exits 2
    assert (
        cli_main(
            [
                "--database-path",
                str(local.database_path),
                "sync",
                "review",
                str(run_id),
                str(g_cli),
                "--action",
                "approve",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # CLI: declined interactive confirmation makes zero writes
    monkeypatch.setattr(cli, "interactive_confirm", lambda _p="": False)
    assert (
        cli_main(
            [
                "--database-path",
                str(local.database_path),
                "sync",
                "review",
                str(run_id),
                str(g_cli),
                "--action",
                "approve",
                "--preview-id",
                cli_preview["preview_id"],
            ]
        )
        == 1
    )
    capsys.readouterr()
    assert local.read_page("topics/a")["version"] == 1

    # CLI: confirmed interactive approval applies ONLY g_cli
    monkeypatch.setattr(cli, "interactive_confirm", lambda _p="": True)
    assert (
        cli_main(
            [
                "--database-path",
                str(local.database_path),
                "sync",
                "review",
                str(run_id),
                str(g_cli),
                "--action",
                "approve",
                "--preview-id",
                cli_preview["preview_id"],
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "applied"
    assert local.read_page("topics/a")["version"] == 2


def test_a_link_applies_even_when_the_page_text_changed(tmp_path: Path):
    from wikibricks.curation import store_manifest

    local = SQLiteStore(tmp_path / "local.db")
    local.migrate()
    for path in ("topics/one", "topics/two"):
        local.write_page(path, path, {"summary": "Card", "body": "Before."})
    base = local.current_page_state("topics/one")
    local.write_page("topics/one", "topics/one", {"summary": "Card", "body": "After."})
    manifest = build_manifest(
        replica_id=get_or_create_replica_id(local),
        input_watermark=1,
        patches=[
            create_patch(
                operation="add_link",
                path="topics/one",
                proposal={"target_path": "topics/two", "link_type": "related"},
                base_version_id=base["version_id"],
                base_content_hash=base["content_hash"],
                evidence_ids=["session:ev-1"],
                reason="Related work",
                risk_class="low",
            )
        ],
    )
    store_manifest(local, manifest)

    assert apply_run(local, UUID(manifest["run_id"]), policy="safe")["counts"] == {"applied": 1}


def test_cleanup_of_a_retired_page_is_rejected_with_the_right_reason(tmp_path):
    from wikibricks.curation.planning import preflight_group

    local = SQLiteStore(tmp_path / "retired.db")
    local.migrate()
    local.write_page("topics/old", "Old", {"summary": "Old", "body": "old"})
    local.write_page("topics/new", "New", {"summary": "New", "body": "new"})
    base = local.current_page_state("topics/old")
    patches = [
        create_patch(
            operation=operation,
            path="topics/old",
            proposal={"target_path": "topics/new"},
            base_version_id=base["version_id"],
            base_content_hash=base["content_hash"],
            evidence_ids=["topics/old"],
            reason="Clean up the duplicate.",
            risk_class="high",
        )
        for operation in ("retarget_links", "add_alias")
    ]
    with local.connection(write=True) as conn:
        conn.execute("UPDATE pages SET status = 'superseded' WHERE path = 'topics/old'")
        _statuses, conflicts = preflight_group(conn, patches)
    assert [item["reason"] for item in conflicts] == ["page is already superseded"] * 2


def test_health_and_review_do_not_count_a_group_that_was_already_applied(tmp_path, curation_remote_url: str):
    from wikibricks.doctor import build_doctor_report
    from wikibricks.web_queries import pending_review_summary

    local = SQLiteStore(tmp_path / "counts.db")
    remote = PostgresStore(curation_remote_url)
    local.migrate()
    _reset(remote)
    patches = [
        create_patch(
            operation="create_page",
            path=path,
            proposal=_proposal(path, "same text"),
            evidence_ids=["session:1"],
            reason="New page.",
            risk_class=risk,
        )
        for path, risk in (("topics/known", "low"), ("topics/waiting", "high"))
    ]
    manifest = _publish_and_pull(local, remote, patches)
    known = patches[0]["proposal"]
    local.write_page(
        "topics/known",
        known["title"],
        known["content"],
        page_type=known["page_type"],
        tags=known["tags"],
        source_ids=known["source_ids"],
    )

    result = apply_run(local, UUID(manifest["run_id"]), policy="safe")

    assert result["counts"] == {"applied": 1, "review_required": 1}
    with local.connection() as conn:
        assert conn.execute("SELECT status FROM curation_receipts").fetchall()[0][0] == "already_applied"
        assert pending_review_summary(conn)["pending_groups"] == 1
    report = build_doctor_report(local.database_path, home=tmp_path)
    assert report["review"]["pending_groups"] == 1
