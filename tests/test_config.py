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
        ("unknown: true\n", "unknown"),
        ("version: 2\n", "version"),
        ("search:\n  default_results: 0\n", "search.default_results"),
        ("sync:\n  apply_policy: unsafe\n", "sync.apply_policy"),
    ],
)
def test_config_rejects_invalid_values(tmp_path, yaml_text, message):
    path = tmp_path / "config.yml"
    path.write_text(yaml_text)

    with pytest.raises(ValueError, match=message):
        load_config(path, home=tmp_path / "missing", environ={})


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
