"""Tests for Omnigent session continuation, native reopen, and copyable brief fallbacks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from wikibricks import cli as cli_module
from wikibricks.client import WikiClient
from wikibricks.continuation import (
    execute_continuation,
    preview_continue_with,
    preview_reopen_session,
    render_continuation_preview,
    safe_cli_command,
)
from wikibricks.continuity import save_handoff
from wikibricks.models import SessionEvent, SessionRecord
from wikibricks.projects import register_project
from wikibricks.storage.sqlite_store import SQLiteStore


def _write_omnigent_config(home: Path, data: dict) -> Path:
    path = home / ".omnigent" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _fake_runner(
    calls: list[dict],
    *,
    version: str = "0.12.0",
    create_help: str = (
        "Usage: omnigent session create --agent NAME --project-id ID "
        "--workspace PATH --message-file - --server URL"
    ),
    resume_help: str = "Usage: omnigent resume SESSION_ID --server URL",
    resume_supported: bool = True,
    launch_result: CompletedProcess[str] | Exception | None = None,
):
    def run(command: list[str], **kwargs):
        calls.append({"command": list(command), "input": kwargs.get("input")})
        if command[1:] == ["--version"]:
            return CompletedProcess(command, 0, stdout=f"omnigent {version}\n", stderr="")
        if command[1:] == ["session", "create", "--help"]:
            return CompletedProcess(command, 0, stdout=create_help, stderr="")
        if command[1:] == ["resume", "--help"]:
            if not resume_supported:
                return CompletedProcess(command, 2, stdout="", stderr="unknown command resume")
            return CompletedProcess(command, 0, stdout=resume_help, stderr="")
        if isinstance(launch_result, Exception):
            raise launch_result
        if launch_result is not None:
            return launch_result
        return CompletedProcess(command, 0, stdout="created session sess-new-1\n", stderr="")

    return run


def _seed_project(tmp_path: Path) -> tuple[Path, SQLiteStore]:
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(
        store,
        project_key="alpha",
        label="Project Alpha",
        topic_path="topics/alpha",
        omnigent_server="https://omnigent.example.test",
        omnigent_project_id="og-proj-42",
        workspace_root="/work/alpha",
    )
    client = WikiClient(db)
    save_handoff(
        client,
        project="alpha",
        payload={
            "expected_version": 0,
            "summary": "Migrated queue worker to batch commits",
            "completed": ["Added batch commit guard"],
            "decisions": ["Keep SQLite WAL mode as default"],
            "next_action": "Verify batch commit benchmark in codex-native",
            "harness": "claude-native",
        },
    )
    return db, store


def test_continue_with_uses_real_omnigent_project_id_and_pipes_exact_preview_once(
    tmp_path: Path,
):
    _, store = _seed_project(tmp_path)
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})
    calls: list[dict] = []

    preview = preview_continue_with(
        store,
        project="alpha",
        agent="codex-native",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner(calls),
    )

    assert preview["status"] == "ready"
    assert preview["can_launch"] is True
    assert preview["target_server"] == "https://omnigent.example.test"
    assert preview["target_workspace"] == "/work/alpha"
    assert preview["omnigent_project_id"] == "og-proj-42"
    assert preview["command"] == [
        "/tools/omnigent",
        "session",
        "create",
        "--agent",
        "codex-native",
        "--project-id",
        "og-proj-42",
        "--message-file",
        "-",
    ]
    # Preview never launches anything: only --version and --help calls occurred.
    assert all(c["input"] is None for c in calls)
    assert not any("create" in c["command"] and "--help" not in c["command"] for c in calls)
    assert "Verify batch commit benchmark" in preview["copyable_brief"]

    rendered = render_continuation_preview(preview)
    assert "https://omnigent.example.test" in rendered
    assert "codex-native" in rendered
    assert "og-proj-42" in rendered

    launch_calls: list[dict] = []
    outcome = execute_continuation(preview, run=_fake_runner(launch_calls))
    assert outcome["status"] == "launched"
    assert outcome["launched"] is True
    assert len(launch_calls) == 1
    assert launch_calls[0]["command"] == preview["command"]
    assert launch_calls[0]["input"] == preview["copyable_brief"]


def test_continue_with_never_substitutes_wikibricks_key_for_omnigent_project_id(
    tmp_path: Path,
):
    db = tmp_path / "memory.db"
    store = SQLiteStore(db)
    store.migrate()
    register_project(
        store,
        project_key="local-only",
        label="Local Only",
        workspace_root="/work/local-only",
    )
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})

    # Without explicit --workspace, refuses to use WikiBricks key as --project-id
    no_ws = preview_continue_with(
        store,
        project="local-only",
        agent="codex-native",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert no_ws["can_launch"] is False
    assert no_ws["reason"] == "missing_omnigent_project_id"
    assert no_ws["command"] is None
    assert no_ws["copyable_brief"]

    # With explicit matching workspace and CLI workspace support, uses --workspace (never --project-id)
    with_ws = preview_continue_with(
        store,
        project="local-only",
        agent="codex-native",
        workspace="/work/local-only",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert with_ws["can_launch"] is True
    assert "--project-id" not in with_ws["command"]
    assert "--workspace" in with_ws["command"]
    assert "/work/local-only" in with_ws["command"]

    # If CLI lacks workspace flag, falls back cleanly to copyable brief
    no_flag = preview_continue_with(
        store,
        project="local-only",
        agent="codex-native",
        workspace="/work/local-only",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner(
            [],
            create_help="Usage: omnigent session create --agent NAME --project-id ID --message-file -",
        ),
    )
    assert no_flag["can_launch"] is False
    assert no_flag["reason"] == "workspace_flag_unsupported"


def test_continue_with_rejects_server_mismatch_standalone_cursor_unsupported_and_offline(
    tmp_path: Path,
):
    _, store = _seed_project(tmp_path)
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://other-server.example.test"})

    # Different configured server must never silently fall back
    mismatch = preview_continue_with(
        store,
        project="alpha",
        agent="codex-native",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert mismatch["can_launch"] is False
    assert mismatch["reason"] == "server_mismatch"

    # Standalone Cursor is distinct from Omnigent cursor-native
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})
    standalone_cursor = preview_continue_with(
        store,
        project="alpha",
        agent="cursor",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert standalone_cursor["can_launch"] is False
    assert standalone_cursor["reason"] == "standalone_client"
    assert "cursor-native" in standalone_cursor["message"]

    # cursor-native IS accepted as an Omnigent harness
    native_cursor = preview_continue_with(
        store,
        project="alpha",
        agent="cursor-native",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert native_cursor["can_launch"] is True
    assert native_cursor["command"][4] == "cursor-native"

    # Unsupported runtime
    bad_runtime = preview_continue_with(
        store,
        project="alpha",
        agent="mystery-agent",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert bad_runtime["can_launch"] is False
    assert bad_runtime["reason"] == "unsupported_runtime"

    # Missing omnigent binary
    missing = preview_continue_with(
        store,
        project="alpha",
        agent="codex-native",
        home=home,
        which=lambda _: None,
        run=_fake_runner([]),
    )
    assert missing["can_launch"] is False
    assert missing["reason"] == "omnigent_missing"

    # Offline mode never probes subprocesses
    offline_calls: list[dict] = []
    offline = preview_continue_with(
        store,
        project="alpha",
        agent="codex-native",
        home=home,
        offline=True,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner(offline_calls),
    )
    assert offline["can_launch"] is False
    assert offline["reason"] == "offline"
    assert offline_calls == []


def test_reopen_session_validates_compatibility_history_only_and_cross_project(
    tmp_path: Path,
):
    _, store = _seed_project(tmp_path)
    register_project(store, project_key="beta", label="Beta", workspace_root="/work/beta")
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})

    # Compatible server Omnigent session
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="og-sess-live",
            user_id="dev",
            workspace="/work/alpha",
            events=[SessionEvent(external_id="1", kind="user", content="check queue")],
            metadata={
                "omnigent_harness": "claude-native",
                "omnigent_server": "https://omnigent.example.test",
                "omnigent_project_id": "og-proj-42",
            },
        )
    )
    # History-only Omnigent import (local chat.db, no server)
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="og-sess-history",
            user_id="dev",
            workspace="/work/alpha",
            events=[SessionEvent(external_id="1", kind="user", content="old local history")],
            metadata={"title": "old local"},
        )
    )
    # Standalone non-Omnigent session
    store.ingest_session(
        SessionRecord(
            harness="cursor",
            external_id="cursor-sess-1",
            user_id="dev",
            workspace="/work/alpha",
            events=[SessionEvent(external_id="1", kind="user", content="cursor work")],
        )
    )
    # Foreign project session
    store.ingest_session(
        SessionRecord(
            harness="omnigent",
            external_id="og-sess-beta",
            user_id="dev",
            workspace="/work/beta",
            events=[SessionEvent(external_id="1", kind="user", content="beta work")],
            metadata={
                "omnigent_harness": "codex-native",
                "omnigent_server": "https://omnigent.example.test",
            },
        )
    )

    ok = preview_reopen_session(
        store,
        project="alpha",
        session_id="og-sess-live",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert ok["can_launch"] is True
    assert ok["command"] == ["/tools/omnigent", "resume", "og-sess-live"]
    assert ok["original_harness"] == "claude-native"
    assert "original runtime" in ok["message"]

    hist = preview_reopen_session(
        store,
        project="alpha",
        session_id="og-sess-history",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert hist["can_launch"] is False
    assert hist["reason"] == "history_only_import"

    standalone = preview_reopen_session(
        store,
        project="alpha",
        session_id="cursor-sess-1",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert standalone["can_launch"] is False
    assert standalone["reason"] == "standalone_session"

    cross = preview_reopen_session(
        store,
        project="alpha",
        session_id="og-sess-beta",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert cross["can_launch"] is False
    assert cross["reason"] == "cross_project_session"

    no_resume_cap = preview_reopen_session(
        store,
        project="alpha",
        session_id="og-sess-live",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([], resume_supported=False),
    )
    assert no_resume_cap["can_launch"] is False
    assert no_resume_cap["reason"] == "resume_unsupported"


def test_execute_continuation_handles_uncertain_timeout_and_never_retries(tmp_path: Path):
    _, store = _seed_project(tmp_path)
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})

    preview = preview_continue_with(
        store,
        project="alpha",
        agent="codex-native",
        home=home,
        which=lambda name: "/tools/omnigent" if name == "omnigent" else None,
        run=_fake_runner([]),
    )
    assert preview["can_launch"] is True

    timeout_calls: list[dict] = []
    timeout_outcome = execute_continuation(
        preview,
        run=_fake_runner(
            timeout_calls,
            launch_result=subprocess.TimeoutExpired(cmd=preview["command"], timeout=30),
        ),
    )
    assert timeout_outcome["status"] == "uncertain"
    assert timeout_outcome["launched"] is False
    assert timeout_outcome["reason"] == "launch_timeout"
    assert len(timeout_calls) == 1  # Never automatically retried!

    fail_calls: list[dict] = []
    fail_outcome = execute_continuation(
        preview,
        run=_fake_runner(
            fail_calls,
            launch_result=CompletedProcess(preview["command"], 1, stdout="", stderr="503 gateway timeout"),
        ),
    )
    assert fail_outcome["status"] == "uncertain"
    assert len(fail_calls) == 1  # Never automatically retried!


def test_cli_resume_continuation_requires_confirm_and_interactive_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    db, _ = _seed_project(tmp_path)
    home = tmp_path / "home"
    _write_omnigent_config(home, {"server": "https://omnigent.example.test"})
    monkeypatch.setenv("HOME", str(home))
    launched: list[dict] = []

    monkeypatch.setattr(
        "wikibricks.continuation.shutil.which",
        lambda name: "/tools/omnigent" if name == "omnigent" else None,
    )
    monkeypatch.setattr("wikibricks.continuation.subprocess.run", _fake_runner(launched))

    # 1. Default preview without --confirm never launches
    rc_preview = cli_module.main(
        ["--database-path", str(db), "resume", "--project", "alpha", "--continue-with", "codex-native"]
    )
    assert rc_preview == 0
    out_preview = capsys.readouterr().out
    assert "Preview only" in out_preview
    assert not any(c["input"] is not None for c in launched)

    # 2. JSON mode never launches, and --json + --confirm is rejected with exit 2
    rc_json = cli_module.main(
        [
            "--database-path",
            str(db),
            "resume",
            "--project",
            "alpha",
            "--continue-with",
            "codex-native",
            "--json",
        ]
    )
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["can_launch"] is True
    assert not any(c["input"] is not None for c in launched)

    rc_json_confirm = cli_module.main(
        [
            "--database-path",
            str(db),
            "resume",
            "--project",
            "alpha",
            "--continue-with",
            "codex-native",
            "--json",
            "--confirm",
        ]
    )
    assert rc_json_confirm == 2
    capsys.readouterr()

    # 3. Declined interactive confirmation sends nothing
    monkeypatch.setattr("wikibricks.continuation.interactive_confirm", lambda *a, **kw: False)
    rc_cancel = cli_module.main(
        [
            "--database-path",
            str(db),
            "resume",
            "--project",
            "alpha",
            "--continue-with",
            "codex-native",
            "--confirm",
        ]
    )
    assert rc_cancel == 1
    assert "Canceled" in capsys.readouterr().out
    assert not any(c["input"] is not None for c in launched)

    # 4. Confirmed interactively sends exact previewed brief once
    monkeypatch.setattr("wikibricks.continuation.interactive_confirm", lambda *a, **kw: True)
    rc_go = cli_module.main(
        [
            "--database-path",
            str(db),
            "resume",
            "--project",
            "alpha",
            "--continue-with",
            "codex-native",
            "--confirm",
        ]
    )
    assert rc_go == 0
    assert "Launch status: launched" in capsys.readouterr().out
    sent = [c for c in launched if c["input"] is not None]
    assert len(sent) == 1
    assert "Verify batch commit benchmark" in sent[0]["input"]


def test_safe_cli_command_rejects_untrusted_text_and_never_embeds_prompts():
    assert (
        safe_cli_command(project_key="alpha", continue_with="codex-native")
        == "wikibricks resume --project alpha --continue-with codex-native --confirm"
    )
    assert safe_cli_command(project_key="alpha; rm -rf /", continue_with="codex-native") is None
    assert safe_cli_command(project_key="alpha", continue_with="codex\n--secret") is None
