import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from databricks.sdk.errors import NotFound

from wikibricks.config import load_config
from wikibricks.remote import setup
from wikibricks.remote.lakebase import LakebaseTarget
from wikibricks.remote.status import job_url

ROOT = Path(__file__).resolve().parents[1]
TARGET = LakebaseTarget("memory", "production", "primary", "wikibricks", "p")


def _job(job_id, name, owner):
    return SimpleNamespace(job_id=job_id, settings=SimpleNamespace(name=name), creator_user_name=owner)


class FakeWorkspace:
    """The control-plane calls setup makes, with the state they would leave behind."""

    def __init__(self, *, projects=(), jobs=(), models=("model", "embedding")):
        self.projects, self.job_list, self.models = set(projects), list(jobs), models
        self.uploads: dict[str, bytes] = {}
        self.resets: list = []
        self.config = SimpleNamespace(host="https://example.test")
        self.current_user = SimpleNamespace(me=lambda: SimpleNamespace(user_name="me@example.test"))
        self.serving_endpoints = SimpleNamespace(get=self._model)
        self.postgres = SimpleNamespace(get_project=self._project, create_project=self._create_project)
        self.workspace = SimpleNamespace(
            mkdirs=lambda path: None,
            upload=lambda path, content, *, format, overwrite: self.uploads.update({path: content}),
        )
        self.jobs = SimpleNamespace(
            list=lambda name: [job for job in self.job_list if job.settings.name == name],
            reset=lambda job_id, settings: self.resets.append((job_id, settings)),
            create=self._create_job,
        )

    def _model(self, name):
        if name not in self.models:
            raise NotFound(f"{name} does not exist")

    def _project(self, name):
        if name not in self.projects:
            raise NotFound(name)

    def _create_project(self, project, project_id):
        assert project.spec.default_endpoint_settings.suspend_timeout_duration.seconds == 300
        self.projects.add(f"projects/{project_id}")
        return SimpleNamespace(wait=lambda: None)

    def _create_job(self, **settings):
        self.job_list.append(
            _job(7, settings["name"], "me@example.test")
        )
        return SimpleNamespace(job_id=7)


def run(workspace, tmp_path, monkeypatch, *, model="model"):
    monkeypatch.setattr(LakebaseTarget, "fresh_database_url", lambda self: f"dbname={self.database}")
    monkeypatch.setattr(setup, "_ensure_database", lambda url, database: url == "dbname=databricks_postgres")
    return setup.setup_lakebase(
        TARGET,
        config_path=tmp_path / "config.yml",
        model_endpoint=model,
        embedding_endpoint="embedding",
        workspace=workspace,
    )


def test_setup_creates_everything_once_and_updates_it_on_the_next_run(tmp_path, monkeypatch):
    workspace = FakeWorkspace()

    first = run(workspace, tmp_path, monkeypatch)
    second = run(workspace, tmp_path, monkeypatch)

    assert first["project"]["created"] and first["config"]["updated"]
    assert not second["project"]["created"] and not second["config"]["updated"]
    assert first["job"] == second["job"]
    assert [job_id for job_id, _ in workspace.resets] == [7]
    # The app finds the job through these two values, for whoever ran setup in whatever workspace.
    config = load_config(tmp_path / "config.yml", home=tmp_path, environ={})
    assert (config.sync_project, config.sync_workspace_url, config.sync_job_id) == ("memory", "https://example.test", 7)
    assert job_url(config) == first["job"]["url"]


def test_setup_adopts_the_job_a_bundle_deployed_and_ignores_other_people(tmp_path, monkeypatch):
    name = f"[personal] {setup.JOB_NAME}"
    workspace = FakeWorkspace(
        projects=["projects/memory"],
        jobs=[
            _job(1, setup.JOB_NAME, "you@example.test"),
            _job(2, name, "me@example.test"),
        ],
    )

    assert run(workspace, tmp_path, monkeypatch)["job"]["id"] == 2
    assert [(job_id, settings.name) for job_id, settings in workspace.resets] == [(2, name)]


def test_setup_stops_before_it_creates_anything_when_the_model_is_missing(tmp_path, monkeypatch):
    workspace = FakeWorkspace()
    with pytest.raises(NotFound):
        run(workspace, tmp_path, monkeypatch, model="absent")
    assert (workspace.projects, workspace.job_list, workspace.uploads) == (set(), [], {})


def test_setup_deploys_the_same_job_as_the_bundle():
    bundled = yaml.safe_load((ROOT / "resources" / "wikibricks_remote.job.yml").read_text())
    job = bundled["resources"]["jobs"]["wikibricks_remote"]
    settings = setup.job_settings(TARGET, wheel="w.whl", user="u", model_endpoint="m", embedding_endpoint="e")

    def comparable(value: dict) -> dict:
        value = {k: v for k, v in value.items() if k not in ("name", "email_notifications")}
        value["schedule"] = {k: v for k, v in value["schedule"].items() if k != "pause_status"}
        value["tasks"][0]["python_wheel_task"]["named_parameters"] = sorted(
            value["tasks"][0]["python_wheel_task"]["named_parameters"]
        )
        value["environments"][0]["spec"]["dependencies"] = value["environments"][0]["spec"]["dependencies"][1:]
        return value

    assert comparable(settings) == comparable(job)


def test_wheel_holds_the_remote_job_and_its_entry_point():
    name, content = setup.build_wheel()
    with zipfile.ZipFile(BytesIO(content)) as wheel:
        names = wheel.namelist()
        info = name.removesuffix("-py3-none-any.whl") + ".dist-info"
        assert "wikibricks_remote/resources/remote-policy.yml" in names
        assert "wikibricks/sql/migrations/0009_archive_message_text.sql" in names
        assert b"wikibricks_remote.main:main" in wheel.read(f"{info}/entry_points.txt")
        assert b"Name: wikibricks" in wheel.read(f"{info}/METADATA")


def test_config_update_keeps_comments_and_other_keys(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text(
        "version: 1\nsync: # archive\n  # weekly\n  interval_hours: 24\n  project: old\n"
        "daily:\n  before:\n    # fetch first\n    - fetch\n"
    )

    assert setup.update_sync_config(path, {"profile": "p", "project": "memory"})

    text = path.read_text()
    assert "# weekly" in text and "# fetch first" in text
    assert yaml.safe_load(text)["sync"] == {"interval_hours": 24, "project": "memory", "profile": "p"}
    assert not setup.update_sync_config(path, {"profile": "p", "project": "memory"})


def test_config_update_refuses_a_block_it_cannot_edit(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("sync: {project: old}\n")
    with pytest.raises(RuntimeError, match="set these keys under sync yourself"):
        setup.update_sync_config(path, {"project": "memory"})
    assert path.read_text() == "sync: {project: old}\n"
