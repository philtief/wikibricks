from __future__ import annotations

from pathlib import Path

import pytest

from wikibricks.config import WikiBricksConfig, load_config


def test_config_precedence(tmp_path: Path):
    home = tmp_path / "home"
    user = home / ".wikibricks" / "config.yml"
    user.parent.mkdir(parents=True)
    user.write_text("search:\n  default_results: 7\n")
    override = tmp_path / "override.yml"
    override.write_text("sync:\n  batch_size: 25\n")

    config = load_config(
        home=home,
        environ={
            "WIKIBRICKS_CONFIG": str(override),
            "WIKIBRICKS_DATABASE_PATH": str(tmp_path / "explicit.db"),
        },
    )

    assert config.database_path == tmp_path / "explicit.db"
    assert config.search_default_results == 7
    assert config.sync_batch_size == 25
    assert config.sync_apply_policy == "safe"
    assert config.automation_enabled is True
    assert config.automation_poll_seconds == 300
    assert config.automation_local_maintenance_hours == 24
    assert config.sync_interval_hours == 168
    assert config.sync_profile is None
    assert config.sync_project is None


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        ("version: 2\n", "version"),
        ("search:\n  default_results: 0\n", "search.default_results"),
        ("sync:\n  apply_policy: unsafe\n", "sync.apply_policy"),
        ("sync:\n  workspace_url: javascript:x\n", "sync.workspace_url"),
        ("sync:\n  job_id: seven\n", "sync.job_id"),
    ],
)
def test_config_rejects_invalid_values(tmp_path, yaml_text, message):
    path = tmp_path / "config.yml"
    path.write_text(yaml_text)

    with pytest.raises(ValueError, match=message):
        load_config(path, home=tmp_path / "missing", environ={})


def test_keys_from_a_newer_version_warn_once_and_are_ignored(tmp_path: Path, caplog):
    path = tmp_path / "config.yml"
    path.write_text(
        "from_the_future: true\nsearch:\n  default_results: 7\n  also_new: 1\n"
        "projects:\n  alpha:\n    new_field: x\n"
    )

    for _ in range(2):
        config = load_config(path, home=tmp_path / "missing", environ={})

    assert config.search_default_results == 7
    assert set(config.projects) == {"alpha"}
    assert sorted(record.args[0] for record in caplog.records) == [
        "from_the_future",
        "projects.alpha.new_field",
        "search.also_new",
    ]


def test_config_environment_values_and_cli_defaults(tmp_path: Path):
    from wikibricks.cli import build_parser

    config = load_config(
        home=tmp_path,
        environ={
            "WIKIBRICKS_SEARCH_DEFAULT_RESULTS": "8",
            "WIKIBRICKS_SEARCH_MAXIMUM_RESULTS": "12",
            "WIKIBRICKS_PRUNE_ARCHIVED_SESSIONS_AFTER_DAYS": "30",
            "WIKIBRICKS_SYNC_BATCH_SIZE": "40",
            "WIKIBRICKS_SYNC_APPLY_POLICY": "all",
            "WIKIBRICKS_AUTOMATION_ENABLED": "false",
            "WIKIBRICKS_AUTOMATION_POLL_SECONDS": "15",
            "WIKIBRICKS_DATABASE_PATH": str(tmp_path / "memory.db"),
            "WIKIBRICKS_SYNC_INTERVAL_HOURS": "168",
            "WIKIBRICKS_SYNC_PROFILE": "fevm",
            "WIKIBRICKS_SYNC_PROJECT": "wikibricks",
        },
    )
    parser = build_parser(config)

    assert parser.parse_args(["search", "term"]).k == 8
    assert (
        parser.parse_args(["curate"]).prune_archived_sessions_after_days == 30
    )
    lakebase = parser.parse_args(
        [
            "sync",
            "lakebase",
            "--profile",
            "p",
            "--project",
            "project",
            "--drain",
        ]
    )
    assert lakebase.limit == 40
    assert lakebase.drain is True
    assert lakebase.max_batches == 100
    assert parser.parse_args(["sync", "plan", "00000000-0000-0000-0000-000000000001"]).policy == "all"
    assert config.automation_enabled is False
    assert config.automation_poll_seconds == 15
    assert config.database_path == tmp_path / "memory.db"
    assert config.sync_interval_hours == 168
    assert config.sync_profile == "fevm"
    assert config.sync_project == "wikibricks"
    assert isinstance(config, WikiBricksConfig)


def test_cli_build_parser_uses_config_database_url_and_sync_defaults(tmp_path: Path):
    from wikibricks.cli import build_parser

    config = load_config(
        home=tmp_path,
        environ={
            "WIKIBRICKS_DATABASE_URL": "postgresql://example/wikibricks",
            "WIKIBRICKS_SYNC_PROFILE": "fevm",
            "WIKIBRICKS_SYNC_PROJECT": "memory-proj",
            "WIKIBRICKS_SYNC_BRANCH": "staging",
            "WIKIBRICKS_SYNC_ENDPOINT": "secondary",
            "WIKIBRICKS_SYNC_DATABASE": "custom_db",
        },
    )
    parser = build_parser(config)

    parsed_check = parser.parse_args(["check"])
    assert parsed_check.database_url == "postgresql://example/wikibricks"

    # Profile and project are not required when populated from config.
    parsed_sync = parser.parse_args(["sync", "lakebase"])
    assert parsed_sync.profile == "fevm"
    assert parsed_sync.project == "memory-proj"
    assert parsed_sync.branch == "staging"
    assert parsed_sync.endpoint == "secondary"
    assert parsed_sync.database == "custom_db"


def test_capture_config_defaults_disabled_and_requires_explicit_identity(tmp_path: Path):
    defaults = load_config(home=tmp_path, environ={})
    assert defaults.capture_local_enabled is False
    assert defaults.capture_omnigent_server_enabled is False
    assert defaults.capture_interval_seconds == 300
    assert defaults.capture_max_exports_per_tick == 20
    assert defaults.capture_max_list_pages_per_tick == 5
    assert defaults.capture_max_tick_seconds == 120

    # Sync profile never implies permission for Omnigent server capture.
    with pytest.raises(ValueError, match="explicit server, profile, and user_id"):
        load_config(
            home=tmp_path,
            environ={
                "WIKIBRICKS_SYNC_PROFILE": "lakebase-prof",
                "WIKIBRICKS_CAPTURE_OMNIGENT_SERVER_ENABLED": "true",
                "WIKIBRICKS_CAPTURE_OMNIGENT_SERVER": "https://og.example.test",
            },
        )

    with pytest.raises(ValueError, match="capture.local.user_id"):
        load_config(
            home=tmp_path,
            environ={"WIKIBRICKS_CAPTURE_LOCAL_ENABLED": "true"},
        )

    enabled = load_config(
        home=tmp_path,
        environ={
            "WIKIBRICKS_CAPTURE_LOCAL_ENABLED": "true",
            "WIKIBRICKS_CAPTURE_LOCAL_USER_ID": "dev",
            "WIKIBRICKS_CAPTURE_OMNIGENT_SERVER_ENABLED": "true",
            "WIKIBRICKS_CAPTURE_OMNIGENT_SERVER": "https://og.example.test",
            "WIKIBRICKS_CAPTURE_OMNIGENT_PROFILE": "og-prof",
            "WIKIBRICKS_CAPTURE_OMNIGENT_USER_ID": "dev",
        },
    )
    assert enabled.capture_local_enabled is True
    assert enabled.capture_omnigent_server_enabled is True
    assert enabled.capture_omnigent_server_profile == "og-prof"


def test_packaged_defaults_are_read_once_per_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import wikibricks.config as config_module

    monkeypatch.setattr(config_module, "_DEFAULTS_CACHE", None, raising=False)
    first = load_config(home=tmp_path, environ={})

    class ReplacedDefaults:
        def joinpath(self, *_names: str) -> "ReplacedDefaults":
            return self

        def read_text(self, encoding: str = "utf-8") -> str:
            return "version: 1\nnew_top_level_key: true\n"

    monkeypatch.setattr(config_module, "files", lambda _package: ReplacedDefaults())

    second = load_config(home=tmp_path, environ={})

    assert second == first


def test_load_config_returns_an_independent_copy_of_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import wikibricks.config as config_module

    monkeypatch.setattr(config_module, "_DEFAULTS_CACHE", None, raising=False)
    home = tmp_path / "home"
    user = home / ".wikibricks" / "config.yml"
    user.parent.mkdir(parents=True)
    user.write_text("curation:\n  generic_workspaces: [scratch]\nsearch:\n  default_results: 9\n")
    load_config(home=home, environ={})
    user.unlink()

    config = load_config(home=home, environ={})

    assert config.search_default_results != 9
    assert "scratch" not in config.curation_generic_workspaces
