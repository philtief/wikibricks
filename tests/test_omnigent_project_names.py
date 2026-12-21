"""Omnigent project names: bounded lister, stored labels, import/tick wiring, fallback label."""

from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from wikibricks.capture import capture_omnigent_server_tick, import_omnigent_server_manual
from wikibricks.config import load_config
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.omnigent_server import ListSessionsPageResult, list_project_names
from wikibricks.projects import (
    list_projects,
    omnigent_project_key,
    register_project,
    session_project_map,
    sync_omnigent_project_names,
)
from wikibricks.storage.sqlite_store import SQLiteStore

SERVER = "https://example.cloud.databricks.com/api/2.0/omnigent"
PROJECT_ID = "0123456789abcdef0123456789abcdef"
OTHER_ID = "fedcba9876543210fedcba9876543210"


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _page(items: list[dict[str, Any]], *, has_more: bool, last_id: str | None) -> _Response:
    body = {"data": items, "has_more": has_more, "last_id": last_id}
    return _Response(json.dumps(body).encode())


def _store(tmp_path: Path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "memory.db")
    store.migrate()
    return store


def _ingest_og_session(store: SQLiteStore, external_id: str, *, name: str | None = None) -> None:
    metadata: dict[str, Any] = {
        "title": "Plan Acme rollout",
        "omnigent_harness": "claude-native",
        "omnigent_server": SERVER,
        "omnigent_project_id": PROJECT_ID,
    }
    if name:
        metadata["omnigent_project_name"] = name
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id=external_id,
            user_id="alex@example.com",
            events=[SessionEvent("1", "user", "Plan Acme rollout")],
            metadata=metadata,
        )
    )


def _labels(store: SQLiteStore, tmp_path: Path) -> tuple[dict[str, str | None], list[str]]:
    with store.connection() as conn:
        resolutions = session_project_map(conn, home=tmp_path)
        projects = list_projects(conn, home=tmp_path)
    return (
        {sid: res.label for sid, res in resolutions.items()},
        [p.label for p in projects],
    )


# --- lister -----------------------------------------------------------------


def test_list_project_names_paginates_with_bearer_auth_and_skips_nameless_items() -> None:
    requests: list[Any] = []
    pages = [
        _page([{"id": "p1", "name": "Acme API"}, {"id": "p2"}], has_more=True, last_id="p2"),
        _page([{"id": "p3", "name": "  Acme Web  "}], has_more=False, last_id="p3"),
    ]

    def opener(request: Any, timeout: int = 0) -> _Response:
        requests.append((request.full_url, request.get_header("Authorization"), timeout))
        return pages[len(requests) - 1]

    names = list_project_names(SERVER + "/", "tok", opener=opener, timeout_seconds=7)

    assert names == {"p1": "Acme API", "p3": "Acme Web"}
    assert requests[0][0].startswith(f"{SERVER}/v1/projects?")
    assert "limit=" in requests[0][0] and "after=" not in requests[0][0]
    assert "after=p2" in requests[1][0]
    assert all(auth == "Bearer tok" and timeout == 7 for _url, auth, timeout in requests)


def test_list_project_names_stops_at_page_bound() -> None:
    calls = 0

    def opener(request: Any, timeout: int = 0) -> _Response:
        nonlocal calls
        calls += 1
        return _page([{"id": f"p{calls}", "name": f"Project {calls}"}], has_more=True, last_id=f"p{calls}")

    names = list_project_names(SERVER, "tok", opener=opener, max_pages=3)

    assert calls == 3
    assert set(names) == {"p1", "p2", "p3"}


def test_list_project_names_default_bound_is_five_pages() -> None:
    calls = 0

    def opener(request: Any, timeout: int = 0) -> _Response:
        nonlocal calls
        calls += 1
        return _page([{"id": f"p{calls}", "name": "N"}], has_more=True, last_id=f"p{calls}")

    list_project_names(SERVER, "tok", opener=opener)

    assert calls == 5


def test_list_project_names_raises_http_errors() -> None:
    def opener(request: Any, timeout: int = 0) -> _Response:
        raise urllib.error.HTTPError(request.full_url, 500, "boom", None, None)  # type: ignore[arg-type]

    with pytest.raises(urllib.error.HTTPError):
        list_project_names(SERVER, "tok", opener=opener)


# --- projects: stored labels and fallback ------------------------------------


def test_fallback_label_is_short_not_raw_id_and_key_is_unchanged(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _ingest_og_session(store, "s1")

    _by_session, project_labels = _labels(store, tmp_path)

    assert project_labels == ["Omnigent project 01234567"]
    assert PROJECT_ID not in " ".join(project_labels)
    with store.connection() as conn:
        resolution = next(iter(session_project_map(conn, home=tmp_path).values()))
    assert resolution.project_key == omnigent_project_key(SERVER, PROJECT_ID)
    assert resolution.label == "Omnigent project 01234567"


def test_synced_names_label_existing_sessions_without_changing_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _ingest_og_session(store, "s1")
    with store.connection() as conn:
        before = next(iter(session_project_map(conn, home=tmp_path).values()))

    written = sync_omnigent_project_names(store, SERVER + "/", {PROJECT_ID: "Acme API", OTHER_ID: "Acme Web"})

    assert written == 2
    with store.connection() as conn:
        after = next(iter(session_project_map(conn, home=tmp_path).values()))
        assert after.project_key == before.project_key == omnigent_project_key(SERVER, PROJECT_ID)
        assert after.label == "Acme API"
        # A name for a project with no local session adds no empty project to the catalog.
        assert [p.label for p in list_projects(conn, home=tmp_path)] == ["Acme API"]
        rows = conn.execute(
            "SELECT project_key, label, omnigent_server, omnigent_project_id FROM projects ORDER BY label"
        ).fetchall()
    assert [tuple(r) for r in rows] == [
        (omnigent_project_key(SERVER, PROJECT_ID), "Acme API", SERVER, PROJECT_ID),
        (omnigent_project_key(SERVER, OTHER_ID), "Acme Web", SERVER, OTHER_ID),
    ]


def test_synced_name_updates_on_rename_and_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _ingest_og_session(store, "s1")
    assert sync_omnigent_project_names(store, SERVER, {PROJECT_ID: "Acme API"}) == 1
    assert sync_omnigent_project_names(store, SERVER, {PROJECT_ID: "Acme API"}) == 0
    assert sync_omnigent_project_names(store, SERVER, {PROJECT_ID: "Acme Platform"}) == 1

    _labels_by_session, project_labels = _labels(store, tmp_path)
    assert project_labels == ["Acme Platform"]


def test_synced_names_never_override_user_registered_project(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _ingest_og_session(store, "s1")
    register_project(
        store,
        project_key="acme-api",
        label="Acme API (mine)",
        omnigent_server=SERVER,
        omnigent_project_id=PROJECT_ID,
    )

    assert sync_omnigent_project_names(store, SERVER, {PROJECT_ID: "Server Name"}) == 0

    with store.connection() as conn:
        projects = list_projects(conn, home=tmp_path)
        resolution = next(iter(session_project_map(conn, home=tmp_path).values()))
    assert [p.label for p in projects] == ["Acme API (mine)"]
    assert resolution.project_key == "acme-api"


def test_session_metadata_name_is_used_when_no_stored_row(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _ingest_og_session(store, "s1", name="Acme Metadata Name")

    _l, project_labels = _labels(store, tmp_path)

    assert project_labels == ["Acme Metadata Name"]


# --- import wiring -------------------------------------------------------------


def _export_lines(session_id: str, updated_at: int) -> list[str]:
    meta = {
        "record_type": "session_meta",
        "id": session_id,
        "harness": "claude-native",
        "workspace": "/tmp/acme",
        "created_at": updated_at - 10,
        "updated_at": updated_at,
        "title": "Acme planning",
        "sub_agent_name": None,
        "parent_session_id": None,
        "archived": False,
        "agent_name": "Claude",
    }
    user = {
        "record_type": "item",
        "id": f"{session_id}-u",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "Plan the Acme rollout"}],
        "created_at": updated_at - 5,
    }
    return [json.dumps(meta), json.dumps(user)]


def _project_names_in_store(store: SQLiteStore) -> dict[str, str]:
    with store.connection() as conn:
        rows = conn.execute("SELECT omnigent_project_id, label FROM projects").fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def _stored_metadata(store: SQLiteStore) -> dict[str, Any]:
    with store.connection() as conn:
        raw = conn.execute("SELECT metadata FROM sessions").fetchone()[0]
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def test_manual_import_fetches_names_once_and_upserts_them(tmp_path: Path) -> None:
    store = _store(tmp_path)
    name_calls: list[str] = []

    def names_fn(server: str, token: str, **_kw: Any) -> dict[str, str]:
        name_calls.append(token)
        return {PROJECT_ID: "Acme API"}

    result = import_omnigent_server_manual(
        store,
        server=SERVER,
        profile="p",
        user_id="alex@example.com",
        list_fn=lambda server, token: [
            {"id": "s1", "updated_at": 100, "project_id": PROJECT_ID},
            {"id": "s2", "updated_at": 101, "project_id": PROJECT_ID},
        ],
        export_fn=lambda server, sid: _export_lines(sid, 100 if sid == "s1" else 101),
        token_fn=lambda profile: "tok",
        project_names_fn=names_fn,
    )

    assert result["imported"] == 2 and result["errors"] == 0
    assert name_calls == ["tok"]
    assert _project_names_in_store(store) == {PROJECT_ID: "Acme API"}
    with store.connection() as conn:
        metas = [json.loads(r[0]) for r in conn.execute("SELECT metadata FROM sessions")]
    assert {m["omnigent_project_name"] for m in metas} == {"Acme API"}
    _l, project_labels = _labels(store, tmp_path)
    assert project_labels == ["Acme API"]


def test_manual_import_survives_name_lister_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path)

    def broken(server: str, token: str, **_kw: Any) -> dict[str, str]:
        raise urllib.error.URLError("unreachable")

    result = import_omnigent_server_manual(
        store,
        server=SERVER,
        profile="p",
        user_id="alex@example.com",
        list_fn=lambda server, token: [{"id": "s1", "updated_at": 100, "project_id": PROJECT_ID}],
        export_fn=lambda server, sid: _export_lines(sid, 100),
        token_fn=lambda profile: "tok",
        project_names_fn=broken,
    )

    assert result == {"scanned": 1, "imported": 1, "skipped": 0, "errors": 0}
    assert any("project names unavailable" in r.getMessage() for r in caplog.records)
    assert _project_names_in_store(store) == {}
    _l, project_labels = _labels(store, tmp_path)
    assert project_labels == ["Omnigent project 01234567"]


# --- tick wiring ----------------------------------------------------------------


def _tick_config(tmp_path: Path, store: SQLiteStore):
    return replace(
        load_config(home=tmp_path, environ={"WIKIBRICKS_DATABASE_PATH": str(tmp_path / "memory.db")}),
        capture_omnigent_server_enabled=True,
        capture_omnigent_server=SERVER,
        capture_omnigent_server_profile="prof",
        capture_omnigent_server_user_id="alex@example.com",
        capture_interval_seconds=300,
    )


def _fake_list(server: str, token: str, **_kw: Any) -> ListSessionsPageResult:
    return ListSessionsPageResult(
        sessions=[{"id": "s1", "updated_at": 1000, "project_id": PROJECT_ID}],
        pages_fetched=1,
        has_more=False,
        next_after=None,
        truncated=False,
        ordering="unknown",
    )


def test_tick_fetches_names_once_and_labels_new_sessions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    name_calls: list[str] = []

    def names_fn(server: str, token: str, **_kw: Any) -> dict[str, str]:
        name_calls.append(server)
        return {PROJECT_ID: "Acme API"}

    result = capture_omnigent_server_tick(
        store,
        _tick_config(tmp_path, store),
        now=2000.0,
        list_bounded_fn=_fake_list,
        export_fn=lambda server, sid, **kw: _export_lines(sid, 1000),
        token_fn=lambda profile, **kw: "tok",
        list_projects_fn=names_fn,
    )

    assert result["status"] != "error"
    assert result["imported"] == 1
    assert name_calls == [SERVER]
    assert _project_names_in_store(store) == {PROJECT_ID: "Acme API"}
    assert _stored_metadata(store)["omnigent_project_name"] == "Acme API"


def test_tick_survives_name_lister_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = _store(tmp_path)

    def broken(server: str, token: str, **_kw: Any) -> dict[str, str]:
        raise urllib.error.URLError("unreachable")

    result = capture_omnigent_server_tick(
        store,
        _tick_config(tmp_path, store),
        now=2000.0,
        list_bounded_fn=_fake_list,
        export_fn=lambda server, sid, **kw: _export_lines(sid, 1000),
        token_fn=lambda profile, **kw: "tok",
        list_projects_fn=broken,
    )

    assert result["status"] != "error"
    assert result["imported"] == 1
    assert result.get("errors", 0) == 0
    assert any("project names unavailable" in r.getMessage() for r in caplog.records)
    assert _project_names_in_store(store) == {}
