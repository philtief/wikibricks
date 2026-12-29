from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from jsonschema import Draft202012Validator

from tests.conftest import create_archive_database
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.postgres_store import PostgresStore
from wikibricks.remote.lakebase import sync_to_archive
from wikibricks.storage.sqlite_store import SQLiteStore

ROOT = Path(__file__).parents[1]


def test_model_json_parser_accepts_trailing_commentary():
    from wikibricks_remote.main import _json_content

    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content='{"proposals": []}\nThe wiki is already clean.'
                )
            )
        ]
    )

    assert _json_content(response) == {"proposals": []}


@pytest.fixture(scope="module")
def maintenance_url(postgres_url: str) -> str:
    return create_archive_database(postgres_url, "wikibricks_remote_maintenance_test")


def _archive_page(local: SQLiteStore, remote_url: str, suffix: str) -> None:
    local.migrate()
    remote = PostgresStore(remote_url)
    remote.migrate()
    remote.clear_all()
    local.write_page(
        f"topics/{suffix}",
        suffix.title(),
        {"summary": "archived evidence", "body": f"Evidence for {suffix}."},
    )
    assert sync_to_archive(local, remote_url)["acknowledged"] == 1


def test_remote_resources_are_readable_and_schema_validates_proposals():
    from wikibricks_remote.resources import load_policy, load_prompt, load_schema

    policy = load_policy()
    prompt = load_prompt()
    schema = load_schema()
    Draft202012Validator.check_schema(schema)

    assert policy.max_events_per_replica == 500
    assert policy.max_batches_per_replica == 40
    assert policy.max_event_chars == 2000
    assert policy.max_run_seconds == 4200
    assert policy.model_timeout_seconds == 600
    assert policy.allowed_operations == (
        "create_page",
        "update_page",
        "add_link",
        "retarget_links",
        "add_alias",
        "supersede_page",
    )
    assert policy.allowed_link_types == (
        "related",
        "supports",
        "contradicts",
        "depends_on",
    )
    assert policy.max_search_chunk_chars == 12000
    assert policy.max_index_pages == 2000
    assert policy.embedding_dimension == 1024
    assert policy.max_embedding_documents == 500
    assert policy.embedding_batch_size == 32
    assert policy.max_query_documents == 50
    assert policy.pages_per_query == 10
    assert "immutable manifest" in prompt


def test_remote_link_proposals_are_policy_bounded():
    from wikibricks_remote.maintenance import build_patches
    from wikibricks_remote.resources import load_policy

    source_id = uuid4()
    target_id = uuid4()
    pages = [
        {
            "evidence_id": "archive-event:source",
            "path": "topics/source",
            "title": "Source",
            "page_type": "concept",
            "content": {"summary": "Source", "body": "One"},
            "tags": [],
            "source_ids": [],
            "base_version_id": str(source_id),
            "base_content_hash": "a" * 64,
        },
        {
            "evidence_id": "archive-event:target",
            "path": "topics/target",
            "title": "Target",
            "page_type": "concept",
            "content": {"summary": "Target", "body": "Two"},
            "tags": [],
            "source_ids": [],
            "base_version_id": str(target_id),
            "base_content_hash": "b" * 64,
        },
    ]
    raw = {
        "proposals": [
            {
                "group": "relationship",
                "operation": "add_link",
                "path": "topics/source",
                "title": None,
                "page_type": None,
                "summary": None,
                "body": None,
                "tags": [],
                "source_ids": [],
                "target_path": "topics/target",
                "link_type": "related",
                "evidence_ids": [
                    "archive-event:source",
                    "archive-event:target",
                ],
                "reason": "The pages have a relationship.",
                "risk_class": "low",
            }
        ]
    }

    patches = build_patches(
        raw,
        run_id=uuid4(),
        pages=pages,
        evidence_ids=set(),
        policy=load_policy(),
    )

    assert patches[0]["proposal"] == {
        "target_path": "topics/target",
        "link_type": "related",
    }

    raw["proposals"][0]["link_type"] = "duplicate"
    with pytest.raises(ValueError, match="link type"):
        build_patches(
            raw,
            run_id=uuid4(),
            pages=pages,
            evidence_ids=set(),
            policy=load_policy(),
        )


def test_remote_maintenance_publishes_once_for_one_archive_watermark(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(maintenance_url)
    _archive_page(local, maintenance_url, "weekly-source")
    calls = 0

    def propose(_system, request, _schema):
        nonlocal calls
        calls += 1
        evidence_id = request["evidence"][0]["evidence_id"]
        return {
            "proposals": [
                {
                    "group": "weekly-source",
                    "operation": "create_page",
                    "path": "synthesis/weekly-source",
                    "title": "Weekly source synthesis",
                    "page_type": "synthesis",
                    "summary": "A curated weekly summary.",
                    "body": "The archived source supports this synthesis.",
                    "tags": ["weekly"],
                    "source_ids": ["session:weekly-source"],
                    "target_path": None,
                    "evidence_ids": [evidence_id],
                    "reason": "Preserve a reusable conclusion.",
                    "risk_class": "low",
                }
            ]
        }

    policy = replace(load_policy(), max_replicas_per_run=1)
    first = run_maintenance(remote, policy=policy, proposer=propose)
    repeated = run_maintenance(remote, policy=policy, proposer=propose)

    assert {key: value for key, value in first.items() if key != "replica_ids"} == {
        "status": "completed",
        "replicas": 1,
        "published_manifests": 1,
        "proposals": 1,
        "no_changes": 0,
        "dropped_groups": 0,
        "batches": 1,
        "split_batches": 0,
        "pending_sequences": 0,
    }
    assert repeated == {
        "status": "idle",
        "replicas": 0,
        "published_manifests": 0,
        "proposals": 0,
        "no_changes": 0,
        "dropped_groups": 0,
        "batches": 0,
        "split_batches": 0,
        "pending_sequences": 0,
        "replica_ids": [],
    }
    assert calls == 1
    with remote.connection() as conn:
        manifest = conn.execute("SELECT manifest FROM curation_runs").fetchone()[0]
        run = conn.execute(
            "SELECT status, input_watermark FROM remote_maintenance_runs"
        ).fetchone()
    assert manifest["replica_id"] == first["replica_ids"][0]
    assert manifest["patches"][0]["path"] == "synthesis/weekly-source"
    assert manifest["patches"][0]["proposal"]["source_ids"] == [
        "session:weekly-source"
    ]
    assert run == ("published", manifest["input_watermark"])


def _create_page(group: str, path: str, evidence_id: str) -> dict:
    return {
        "group": group,
        "operation": "create_page",
        "path": path,
        "title": path.rsplit("/", 1)[-1].title(),
        "page_type": "synthesis",
        "summary": "A curated summary.",
        "body": "The archived source supports this synthesis.",
        "tags": [],
        "source_ids": [],
        "target_path": None,
        "evidence_ids": [evidence_id],
        "reason": "Preserve a reusable conclusion.",
        "risk_class": "low",
    }


def test_remote_model_sees_only_citable_ids(tmp_path: Path, maintenance_url: str):
    # Archive events also carry entity, version and hash IDs; the model cited one as evidence.
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    _archive_page(SQLiteStore(tmp_path / "local.db"), maintenance_url, "citable")
    seen: dict = {}

    def propose(_system, request, _schema):
        seen["request"] = request
        return {"proposals": []}

    run_maintenance(
        PostgresStore(maintenance_url),
        policy=replace(load_policy(), max_replicas_per_run=1),
        proposer=propose,
    )

    request = seen["request"]
    assert "replica_id" not in request
    assert {key for item in request["evidence"] for key in item} == {
        "evidence_id",
        "sequence",
        "entity_kind",
        "payload",
    }
    assert request["current_pages"]
    assert not any(
        {"base_version_id", "base_content_hash"} & set(page) for page in request["current_pages"]
    )


def test_one_bad_answer_or_group_does_not_fail_the_run(
    tmp_path: Path,
    maintenance_url: str,
):
    # Production failures: a cut-off JSON reply, an entity ID cited as evidence, and a
    # link to a page the request never held. Each one used to fail the whole run.
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    remote = PostgresStore(maintenance_url)
    _archive_page(SQLiteStore(tmp_path / "local.db"), maintenance_url, "mixed")
    with remote.connection() as conn:
        entity_id = conn.execute("SELECT entity_id FROM archive_events").fetchone()[0]
    calls = 0

    def propose(_system, request, _schema):
        nonlocal calls
        calls += 1
        if calls == 1:
            json.loads('{"proposals": [{"body": "cut off')
        evidence_id = request["evidence"][0]["evidence_id"]
        page = request["current_pages"][0]
        return {
            "proposals": [
                _create_page("kept", "synthesis/kept", evidence_id),
                _create_page("miscited", "synthesis/miscited", f"archive-event:{entity_id}"),
                _create_page("unknown-link", "synthesis/linked", evidence_id),
                {
                    **_create_page("unknown-link", page["path"], evidence_id),
                    "operation": "add_link",
                    "target_path": "synthesis/not-in-the-request",
                    "link_type": "related",
                },
            ]
        }

    result = run_maintenance(
        remote,
        policy=replace(load_policy(), max_replicas_per_run=1),
        proposer=propose,
    )

    assert calls == 2
    assert result["published_manifests"] == 1
    assert result["proposals"] == 1
    assert result["dropped_groups"] == 2
    with remote.connection() as conn:
        manifest = conn.execute("SELECT manifest FROM curation_runs").fetchone()[0]
        report = conn.execute("SELECT report FROM remote_maintenance_runs").fetchone()[0]
    assert [patch["path"] for patch in manifest["patches"]] == ["synthesis/kept"]
    assert sorted(report["dropped_groups"]) == ["miscited", "unknown-link"]


def test_no_change_run_advances_the_remote_watermark(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(maintenance_url)
    _archive_page(local, maintenance_url, "already-clean")
    calls = 0

    def no_changes(_system, _request, _schema):
        nonlocal calls
        calls += 1
        return {"proposals": []}

    policy = replace(load_policy(), max_replicas_per_run=1)
    first = run_maintenance(remote, policy=policy, proposer=no_changes)
    repeated = run_maintenance(remote, policy=policy, proposer=no_changes)

    assert first["no_changes"] == 1
    assert repeated["status"] == "idle"
    assert calls == 1


def _archive_session(local: SQLiteStore, remote_url: str, events: list[SessionEvent]) -> int:
    local.migrate()
    remote = PostgresStore(remote_url)
    remote.migrate()
    remote.clear_all()
    for summary in ("first", "second"):
        local.write_page("topics/catch-up", "Catch up", {"summary": summary, "body": summary})
    local.ingest_session(
        SessionRecord(harness="omnigent", external_id="long-session", user_id="u", events=events)
    )
    sync_to_archive(local, remote_url)
    with remote.connection() as conn:
        return int(conn.execute("SELECT max(local_sequence) FROM archive_events").fetchone()[0])


def test_remote_maintenance_reads_messages_in_batches_until_caught_up(
    tmp_path: Path,
    maintenance_url: str,
):
    # Tool output is most of the archive; one bounded call a week never reached recent work.
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    events = []
    for index in range(6):
        events.append(SessionEvent(f"u{index}", "user", f"question {index} " + "x" * 3000))
        events.append(SessionEvent(f"t{index}", "tool_result", "tool output " * 500))
    events.append(SessionEvent("tail", "tool_call", "trailing tool call"))
    archived = _archive_session(SQLiteStore(tmp_path / "local.db"), maintenance_url, events)
    remote = PostgresStore(maintenance_url)
    seen: list[list[dict]] = []

    def propose(_system, request, _schema):
        seen.append(request["evidence"])
        return {"proposals": []}

    policy = replace(
        load_policy(),
        max_replicas_per_run=1,
        max_input_chars=3000,
        max_event_chars=1000,
        max_batches_per_replica=2,
    )
    first = run_maintenance(remote, policy=policy, proposer=propose)
    second = run_maintenance(remote, policy=policy, proposer=propose)

    assert (first["batches"], second["batches"]) == (2, 2)
    assert first["pending_sequences"] > 0
    assert second["pending_sequences"] == 0
    assert run_maintenance(remote, policy=policy, proposer=propose)["status"] == "idle"
    items = [item for batch in seen for item in batch]
    pages = [item["payload"] for item in items if item["entity_kind"] == "page_version"]
    messages = [item["payload"] for item in items if item["entity_kind"] != "page_version"]
    assert [page["content"]["summary"] for page in pages] == ["second"]
    assert [message["kind"] for message in messages] == ["user"] * 6
    assert all(len(message["content"]) == 1000 and message["content_truncated"] for message in messages)
    assert {key for message in messages for key in message} <= {
        "kind", "content", "content_truncated", "harness", "workspace",
        "session_external_id", "source_created_at", "metadata",
    }
    with remote.connection() as conn:
        watermark = conn.execute("SELECT max(input_watermark) FROM remote_maintenance_runs").fetchone()[0]
    assert watermark == archived


def test_text_copied_into_a_forked_session_is_read_once(tmp_path: Path, maintenance_url: str):
    from wikibricks.remote.lakebase import curation_backlog
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    history = [SessionEvent("u0", "user", "how do forks work"), SessionEvent("a0", "assistant", "they copy")]
    _archive_session(local, maintenance_url, history)
    local.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="fork",
            user_id="u",
            events=[*history, SessionEvent("u1", "user", "a new question")],
        )
    )
    sync_to_archive(local, maintenance_url)
    remote = PostgresStore(maintenance_url)
    assert curation_backlog(maintenance_url)["pending_messages"] == 3
    seen: list[str] = []

    def propose(_system, request, _schema):
        seen.extend(
            item["payload"]["content"] for item in request["evidence"] if item["entity_kind"] != "page_version"
        )
        return {"proposals": []}

    run_maintenance(remote, policy=load_policy(), proposer=propose)

    assert seen == ["how do forks work", "they copy", "a new question"]
    backlog = curation_backlog(maintenance_url)
    assert backlog["pending_messages"] == 0
    assert backlog["last_batch_at"]


def test_a_batch_the_model_cannot_answer_is_split_and_later_work_still_runs(
    tmp_path: Path, maintenance_url: str
):
    # Five weekly runs in a row failed on the same oversized window in November.
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    events = [SessionEvent(f"u{index}", "user", f"question {index} " + "x" * 900) for index in range(12)]
    _archive_session(SQLiteStore(tmp_path / "local.db"), maintenance_url, events)
    remote = PostgresStore(maintenance_url)
    sizes: list[int] = []

    def propose(_system, request, _schema):
        sizes.append(len(request["evidence"]))
        if len(request["evidence"]) > 6:
            raise TimeoutError("Timed out after 0:05:00")
        return {"proposals": []}

    policy = replace(load_policy(), max_input_chars=20000)
    result = run_maintenance(remote, policy=policy, proposer=propose)
    assert result["pending_sequences"] == 0
    assert result["split_batches"] >= 1
    assert max(sizes) > 6

    def broken(_system, _request, _schema):
        raise RuntimeError("curation model output is not valid JSON")

    remote.clear_all()
    _archive_session(SQLiteStore(tmp_path / "other.db"), maintenance_url, events)
    with pytest.raises(RuntimeError, match="not valid JSON"):
        run_maintenance(remote, policy=policy, proposer=broken)


def test_remote_maintenance_starts_no_batch_after_its_run_deadline(
    tmp_path: Path,
    maintenance_url: str,
    monkeypatch: pytest.MonkeyPatch,
):
    # A batch's model call takes about two minutes; 24 of them overran the job timeout.
    import wikibricks_remote.maintenance as maintenance
    from wikibricks_remote.resources import load_policy

    events = [SessionEvent(f"u{index}", "user", f"question {index} " + "x" * 3000) for index in range(6)]
    _archive_session(SQLiteStore(tmp_path / "local.db"), maintenance_url, events)
    clock = [0.0]
    monkeypatch.setattr(maintenance.time, "monotonic", lambda: clock[0])

    def slow_propose(_system, _request, _schema):
        clock[0] += 100
        return {"proposals": []}

    policy = replace(
        load_policy(),
        max_replicas_per_run=1,
        max_input_chars=3000,
        max_event_chars=1000,
        max_run_seconds=150,
    )
    result = maintenance.run_maintenance(
        PostgresStore(maintenance_url), policy=policy, proposer=slow_propose
    )

    assert result["batches"] == 2
    assert result["pending_sequences"] > 0


def test_a_window_without_messages_advances_without_a_model_call(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    remote = PostgresStore(maintenance_url)
    _archive_page(SQLiteStore(tmp_path / "local.db"), maintenance_url, "tools-first")
    policy = replace(load_policy(), max_replicas_per_run=1)
    run_maintenance(remote, policy=policy, proposer=lambda *_: {"proposals": []})
    local = SQLiteStore(tmp_path / "local.db")
    local.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="tools-only",
            user_id="u",
            events=[SessionEvent("t", "tool_result", "output")],
        )
    )
    sync_to_archive(local, maintenance_url)

    def fail(*_):
        raise AssertionError("no message to curate")

    result = run_maintenance(remote, policy=policy, proposer=fail)

    assert (result["batches"], result["no_changes"], result["pending_sequences"]) == (1, 1, 0)
    assert run_maintenance(remote, policy=policy, proposer=fail)["status"] == "idle"


def test_remote_maintenance_curates_from_hybrid_candidates(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy
    from wikibricks_remote.search import CandidateSelection

    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(maintenance_url)
    local.migrate()
    remote.migrate()
    remote.clear_all()
    for path in ("topics/source", "topics/target"):
        local.write_page(
            path,
            path.rsplit("/", 1)[1].title(),
            {"summary": path, "body": f"Evidence for {path}."},
        )
    assert sync_to_archive(local, maintenance_url, drain=True)["acknowledged"] == 2
    captured = {}

    def candidates(_replica_id, _watermark, evidence):
        pages = []
        for item in evidence:
            payload = item["payload"]
            pages.append(
                {
                    "evidence_id": item["evidence_id"],
                    "path": payload["path"],
                    "title": payload["title"],
                    "page_type": payload["page_type"],
                    "content": payload["content"],
                    "tags": payload["tags"],
                    "source_ids": payload["source_ids"],
                    "base_version_id": item["version_id"],
                    "base_content_hash": item["payload_hash"],
                }
            )
        similarity = (
            {
                "query_evidence_id": pages[0]["evidence_id"],
                "query_document_id": str(uuid4()),
                "candidates": [
                    {
                        "path": pages[1]["path"],
                        "evidence_id": pages[1]["evidence_id"],
                        "vector_rank": 1,
                        "keyword_rank": 2,
                        "rrf_score": 0.03,
                    }
                ],
            },
        )
        return CandidateSelection("available", tuple(pages), similarity, 1, 1, 1)

    def propose(_system, request, _schema):
        captured.update(request)
        pages = {page["path"]: page for page in request["current_pages"]}
        return {
            "proposals": [
                {
                    "group": "relationship",
                    "operation": "add_link",
                    "path": "topics/source",
                    "title": None,
                    "page_type": None,
                    "summary": None,
                    "body": None,
                    "tags": [],
                    "source_ids": [],
                    "target_path": "topics/target",
                    "link_type": "related",
                    "evidence_ids": [
                        pages["topics/source"]["evidence_id"],
                        pages["topics/target"]["evidence_id"],
                    ],
                    "reason": "The archived pages describe related concepts.",
                    "risk_class": "low",
                }
            ]
        }

    result = run_maintenance(
        remote,
        policy=replace(load_policy(), max_replicas_per_run=1),
        proposer=propose,
        candidate_provider=candidates,
    )

    assert result["search_status"] == "available"
    assert len(captured["similarity_candidates"]) == 1
    with remote.connection() as conn:
        operation = conn.execute("SELECT operation FROM curation_patches").fetchone()[0]
    assert operation == "add_link"


def test_search_failure_does_not_advance_the_maintenance_watermark(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(maintenance_url)
    _archive_page(local, maintenance_url, "search-failure")

    def fail_search(_replica_id, _watermark, _evidence):
        raise RuntimeError("embedding endpoint failed")

    with pytest.raises(RuntimeError, match="embedding endpoint failed"):
        run_maintenance(
            remote,
            policy=replace(load_policy(), max_replicas_per_run=1),
            proposer=lambda *_args: {"proposals": []},
            candidate_provider=fail_search,
        )
    with remote.connection() as conn:
        runs = conn.execute("SELECT count(*) FROM remote_maintenance_runs").fetchone()[0]
        manifests = conn.execute("SELECT count(*) FROM curation_runs").fetchone()[0]
    assert (runs, manifests) == (0, 0)


def test_bundle_defines_one_bounded_weekly_serverless_wheel_job():
    bundle = yaml.safe_load((ROOT / "databricks.yml").read_text())
    job_file = ROOT / "resources" / "wikibricks_remote.job.yml"
    job = yaml.safe_load(job_file.read_text())["resources"]["jobs"][
        "wikibricks_remote"
    ]

    assert bundle["variables"]["schedule_pause_status"]["default"] == "PAUSED"
    assert bundle["targets"]["personal"]["variables"][
        "schedule_pause_status"
    ] == "PAUSED"
    assert job["schedule"] == {
        "quartz_cron_expression": "0 0 4 ? * SUN",
        "timezone_id": "UTC",
        "pause_status": "${var.schedule_pause_status}",
    }
    assert job["max_concurrent_runs"] == 1
    assert job["timeout_seconds"] == 5400
    assert len(job["tasks"]) == 1
    task = job["tasks"][0]
    assert task["timeout_seconds"] == 5400
    from wikibricks_remote.resources import load_policy

    policy = load_policy()
    assert job["timeout_seconds"] - policy.max_run_seconds >= 2 * policy.model_timeout_seconds
    assert task["max_retries"] == 1
    assert "libraries" not in task
    assert task["python_wheel_task"] == {
        "package_name": "wikibricks",
        "entry_point": "wikibricks-remote-maintenance",
        "named_parameters": {
            "project": "${var.lakebase_project}",
            "branch": "${var.lakebase_branch}",
            "endpoint": "${var.lakebase_endpoint}",
            "database": "${var.lakebase_database}",
            "model-endpoint": "${var.model_endpoint}",
            "embedding-endpoint": "${var.embedding_endpoint}",
        },
    }
    assert job["environments"] == [
        {
            "environment_key": "remote",
            "spec": {
                "client": "4",
                "dependencies": [
                    "../dist/*.whl",
                    "databricks-sdk>=0.85.0",
                    "psycopg[binary]==3.2.13",
                ],
            },
        }
    ]
    assert json.loads(
        (
            ROOT
            / "src/wikibricks_remote/resources/curation-proposals.schema.json"
        ).read_text()
    )["type"] == "object"


def test_drop_invalid_groups_caps_proposals_by_whole_groups_without_key_collision():
    from wikibricks_remote.proposals import build_patches, drop_invalid_groups
    from wikibricks_remote.resources import load_policy

    run_id = uuid4()
    ev = "archive-event:1"
    policy = replace(load_policy(), max_proposals_per_replica=3)
    raw = {
        "proposals": [
            # Invalid non-string group keys must not collide with valid "1" or "None" groups.
            {**_create_page("1", "synthesis/bad-int", ev), "group": 1},
            {**_create_page("None", "synthesis/bad-none", ev), "group": None},
            _create_page("1", "synthesis/one-a", ev),
            _create_page("1", "synthesis/one-b", ev),
            _create_page("None", "synthesis/none-a", ev),
            # Next group would push total to 5 (> 3), so it and any following group overflow.
            _create_page("overflow-a", "synthesis/over-a1", ev),
            _create_page("overflow-a", "synthesis/over-a2", ev),
            _create_page("overflow-b", "synthesis/over-b1", ev),
        ]
    }

    rejected = drop_invalid_groups(
        raw,
        run_id=run_id,
        pages=[],
        evidence_ids={ev},
        policy=policy,
    )

    assert [p["path"] for p in raw["proposals"]] == [
        "synthesis/one-a",
        "synthesis/one-b",
        "synthesis/none-a",
    ]
    assert "1" not in rejected
    assert "None" not in rejected
    assert "overflow-a" in rejected
    assert "overflow-b" in rejected
    # Two invalid non-string groups + two overflow groups = 4 rejected entries.
    assert len(rejected) == 4
    patches = build_patches(
        raw,
        run_id=run_id,
        pages=[],
        evidence_ids={ev},
        policy=policy,
    )
    assert len(patches) == 3


def test_run_maintenance_skips_when_advisory_lock_is_held(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import _MAINTENANCE_LOCK_KEY, run_maintenance
    from wikibricks_remote.resources import load_policy

    remote = PostgresStore(maintenance_url)
    _archive_page(SQLiteStore(tmp_path / "local.db"), maintenance_url, "locked-page")

    with remote.connection() as lock_conn:
        assert lock_conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s))",
            (_MAINTENANCE_LOCK_KEY,),
        ).fetchone()[0] is True
        try:
            result = run_maintenance(
                remote,
                policy=replace(load_policy(), max_replicas_per_run=1),
                proposer=lambda *_: (_ for _ in ()).throw(AssertionError("should not run")),
            )
        finally:
            lock_conn.execute(
                "SELECT pg_advisory_unlock(hashtext(%s))",
                (_MAINTENANCE_LOCK_KEY,),
            )

    assert result["status"] == "locked"
    assert result["batches"] == 0


def test_current_pages_excludes_pages_with_applied_supersede_receipt(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks.curation import apply_run, build_manifest, pull_manifests
    from wikibricks_remote.maintenance import _current_pages
    from wikibricks_remote.proposals import build_patches
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    remote = PostgresStore(maintenance_url)
    local.migrate()
    remote.migrate()
    remote.clear_all()
    local.write_page("topics/keep", "Keep", {"summary": "keep", "body": "Canonical page."})
    local.write_page("topics/old", "Old", {"summary": "old", "body": "Duplicate page."})
    assert sync_to_archive(local, maintenance_url, drain=True)["acknowledged"] == 2

    with remote.connection() as conn:
        replica_id, watermark = conn.execute(
            "SELECT replica_id, max(local_sequence) FROM archive_events GROUP BY replica_id"
        ).fetchone()
        pages_before = _current_pages(conn, replica_id=replica_id, watermark=watermark, maximum=20)
    assert [p["path"] for p in pages_before] == ["topics/keep", "topics/old"]

    old_page = next(p for p in pages_before if p["path"] == "topics/old")
    keep_page = next(p for p in pages_before if p["path"] == "topics/keep")
    run_id = uuid4()
    patches = build_patches(
        {
            "proposals": [
                {
                    "group": "dedup",
                    "operation": "supersede_page",
                    "path": "topics/old",
                    "title": None,
                    "page_type": None,
                    "summary": None,
                    "body": None,
                    "tags": [],
                    "source_ids": [],
                    "target_path": "topics/keep",
                    "evidence_ids": [old_page["evidence_id"], keep_page["evidence_id"]],
                    "reason": "Duplicate of topics/keep.",
                    "risk_class": "high",
                }
            ]
        },
        run_id=run_id,
        pages=pages_before,
        evidence_ids=set(),
        policy=load_policy(),
    )
    manifest = build_manifest(
        replica_id=replica_id,
        input_watermark=watermark,
        patches=patches,
        run_id=run_id,
    )
    from wikibricks.curation import publish_manifest

    publish_manifest(remote, manifest)
    pull_manifests(local, remote, replica_id=replica_id)
    assert apply_run(local, run_id, policy="all")["counts"] == {"applied": 1}
    assert sync_to_archive(local, maintenance_url, drain=True)["acknowledged"] >= 1

    with remote.connection() as conn:
        new_watermark = conn.execute(
            "SELECT max(local_sequence) FROM archive_events WHERE replica_id = %s",
            (replica_id,),
        ).fetchone()[0]
        pages_after = _current_pages(conn, replica_id=replica_id, watermark=new_watermark, maximum=20)

    assert [p["path"] for p in pages_after] == ["topics/keep"]


def test_run_maintenance_refreshes_database_url_per_batch(
    tmp_path: Path,
    maintenance_url: str,
):
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    events = [SessionEvent(f"u{i}", "user", f"question {i} " + "x" * 3000) for i in range(4)]
    _archive_session(SQLiteStore(tmp_path / "local.db"), maintenance_url, events)
    remote = PostgresStore(maintenance_url)
    refreshes = 0

    def refresh() -> str:
        nonlocal refreshes
        refreshes += 1
        return maintenance_url

    policy = replace(
        load_policy(),
        max_replicas_per_run=1,
        max_input_chars=3000,
        max_event_chars=1000,
        max_batches_per_replica=2,
    )
    result = run_maintenance(
        remote,
        policy=policy,
        proposer=lambda *_: {"proposals": []},
        refresh_database_url=refresh,
    )

    assert result["batches"] == 2
    assert refreshes == 2



def test_later_batches_build_on_the_newest_pages_and_earlier_suggestions(tmp_path: Path, maintenance_url: str):
    # Batches used to read each page as of their own watermark, so most updates arrived stale.
    from wikibricks.automation import apply_pending_runs
    from wikibricks.curation import get_or_create_replica_id, pull_manifests
    from wikibricks_remote.maintenance import run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    events = [
        SessionEvent(f"u{index}", "user", f"harbor rollout note {index} " + "x" * 3000) for index in range(3)
    ]
    _archive_session(local, maintenance_url, events)
    local.write_page("topics/plan", "Plan", {"summary": "Plan", "body": "Newest line."})
    sync_to_archive(local, maintenance_url, drain=True)
    remote = PostgresStore(maintenance_url)
    seen: list[dict[str, dict]] = []

    def page(operation: str, path: str, body: str, evidence_id: str, risk: str = "low") -> dict:
        return {
            "group": f"{operation}:{path}", "operation": operation, "path": path, "title": path,
            "page_type": "concept", "summary": "Card", "body": body, "tags": [], "source_ids": [],
            "target_path": None, "evidence_ids": [evidence_id], "reason": "New fact.", "risk_class": risk,
        }

    def propose(_system, request, _schema):
        pages = {item["path"]: item for item in request["current_pages"]}
        seen.append(pages)
        number, cited = len(seen), request["evidence"][0]["evidence_id"]
        plan = pages["topics/plan"]["content"]["body"]
        proposals = [page("update_page", "topics/plan", f"{plan}\nFact {number}.", cited)]
        if number == 1:
            proposals.append(page("create_page", "topics/harbor-rollout", "Started.", cited))
            proposals.append(page("create_page", "topics/unrelated-quarterly-budget", "Costs.", cited))
            proposals.append(page("create_page", "topics/harbor-review", "Needs review.", cited, "medium"))
        elif number == 2:
            harbor = pages["topics/harbor-rollout"]["content"]["body"]
            proposals.append(page("update_page", "topics/harbor-rollout", f"{harbor}\nContinued.", cited))
        return {"proposals": proposals}

    policy = replace(load_policy(), max_input_chars=3000, max_event_chars=2500)
    result = run_maintenance(remote, policy=policy, proposer=propose)

    assert result["batches"] >= 3 and result["dropped_groups"] == 0
    assert seen[0]["topics/plan"]["content"]["body"] == "Newest line."
    assert seen[2]["topics/plan"]["content"]["body"] == "Newest line.\nFact 1.\nFact 2."
    assert "topics/unrelated-quarterly-budget" not in seen[1]  # nothing in the batch is about it
    assert "topics/harbor-review" not in seen[1]  # it may never be approved
    pull_manifests(local, remote, replica_id=get_or_create_replica_id(local))
    assert apply_pending_runs(local, policy="safe")["kept_local_runs"] == []
    facts = [f"Fact {number}." for number in range(1, len(seen) + 1)]
    assert local.read_page("topics/plan")["content"]["body"].splitlines() == ["Newest line.", *facts]
    assert local.read_page("topics/harbor-rollout")["content"]["body"] == "Started.\nContinued."


def test_a_rejected_suggestion_is_not_built_on(tmp_path: Path, maintenance_url: str):
    from wikibricks.curation import get_or_create_replica_id
    from wikibricks_remote.maintenance import _pending_suggestions, run_maintenance
    from wikibricks_remote.resources import load_policy

    local = SQLiteStore(tmp_path / "local.db")
    _archive_page(local, maintenance_url, "harbor")
    remote = PostgresStore(maintenance_url)

    def propose(_system, request, _schema):
        return {"proposals": [_create_page("g", "topics/new", request["evidence"][0]["evidence_id"])]}

    run_maintenance(remote, policy=load_policy(), proposer=propose)
    replica_id = get_or_create_replica_id(local)
    with remote.connection() as conn:
        pending = _pending_suggestions(conn, replica_id)
        assert [item["path"] for item in pending] == ["topics/new"]
        conn.execute(
            "INSERT INTO archive_events (event_id, replica_id, local_sequence, entity_kind, entity_id, "
            "version_id, payload_hash, payload) VALUES (%s, %s, 999, 'curation_receipt', %s, %s, %s, %s)",
            (uuid4(), replica_id, uuid4(), uuid4(), "0" * 64,
             json.dumps({"patch_id": pending[0]["evidence_id"].split(":")[1], "status": "kept_local"})),
        )
        assert _pending_suggestions(conn, replica_id) == []


def test_a_page_retired_outside_a_review_group_is_not_shown_to_the_model(tmp_path: Path, maintenance_url: str):
    from wikibricks.curation import get_or_create_replica_id
    from wikibricks.remote.lakebase import sync_to_archive
    from wikibricks_remote.maintenance import _current_pages

    local = SQLiteStore(tmp_path / "local.db")
    _archive_page(local, maintenance_url, "harbor")
    replica_id = get_or_create_replica_id(local)
    with local.connection(write=True) as conn:
        path = conn.execute("SELECT path FROM pages").fetchone()[0]
        conn.execute("UPDATE pages SET status = 'superseded'")

    def current() -> list[str]:
        with PostgresStore(maintenance_url).connection() as conn:
            pages = _current_pages(conn, replica_id=replica_id, watermark=1000, maximum=10)
        return [page["path"] for page in pages]

    assert current() == [path]
    sync_to_archive(local, maintenance_url)
    assert current() == []
