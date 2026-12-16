"""An auto-created run pod serves the app's active version (#152).

The run route builds a run pod when the app has none. That pod used to clone the
repo's default branch, so any pod replacement after a rollback brought the app
back on the latest code while the version tracker still reported the rolled-back
version as active.
"""

from pathlib import Path
import logging

import app.repo_sync as repo_sync
import app.routes.run as run_mod
import app.run_pods as run_pods_mod
import pytest
from app.deps import resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.testclient import TestClient

from app.run_pods import RunPodManager

_GUEST = UserIdentity(id="guest", display_name="Guest", groups=["guest"])

_ACTIVE = {
    "team": "team",
    "app_slug": "app",
    "version": 4,
    "commit_hash": "a1b2c3d4" + "0" * 32,
    "image_tag": "build-pod:build-team-app-1",
    "is_active": 1,
}


class _NoStore:
    def get(self, _team, _app):
        return None


class _Recorder:
    """Run pod manager that records what the route asks it to create."""

    def __init__(self):
        self.created = []

    def find_run_pod(self, _team, _app, **_kwargs):
        return None

    def create_run_pod(self, **kwargs):
        self.created.append(kwargs)
        return {"name": "run-team-app-1", "pod_ip": "10.0.0.9"}


class _Tracker:
    def get_active_version(self, team, app_slug):
        return _ACTIVE


@pytest.fixture
def recorder_client(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    (clone / "team" / "app").mkdir(parents=True)
    (clone / "team" / "app" / "sus.json").write_text("{}")

    recorder = _Recorder()
    # A reservation left by another test would hide the create this one checks.
    monkeypatch.setattr(run_pods_mod, "_recent_creates", {})
    monkeypatch.setattr(repo_sync, "APPS_DIR", clone)
    monkeypatch.setattr(run_mod, "_get_published_store", lambda: _NoStore())
    monkeypatch.setattr(run_mod, "_get_run_pod_mgr", lambda: recorder)
    monkeypatch.setattr(run_mod, "_get_version_tracker", lambda: _Tracker())
    monkeypatch.setenv("SUS_BUILD_IMAGE", "sus-build:latest")
    app.dependency_overrides[resolve_identity] = lambda: _GUEST
    yield TestClient(app), recorder
    app.dependency_overrides.clear()


def test_auto_created_pod_gets_the_active_version_commit(recorder_client):
    client, recorder = recorder_client

    client.get("/run/team/app/proxy/anything")

    assert len(recorder.created) == 1
    assert recorder.created[0]["commit"] == _ACTIVE["commit_hash"]


def test_auto_created_pod_keeps_the_platform_build_image(recorder_client):
    client, recorder = recorder_client

    client.get("/run/team/app/proxy/anything")

    assert recorder.created[0]["image"] == "sus-build:latest"


@pytest.mark.parametrize(
    "bad_hash",
    ["unknown", "--upload-pack=touch /tmp/x", "not-a-commit", "abc123", "A" * 40],
)
def test_auto_created_pod_ignores_an_invalid_commit_hash(
    recorder_client, monkeypatch, caplog, bad_hash
):
    client, recorder = recorder_client

    class _BadTracker:
        def get_active_version(self, team, app_slug):
            return {**_ACTIVE, "commit_hash": bad_hash}

    monkeypatch.setattr(run_mod, "_get_version_tracker", lambda: _BadTracker())

    with caplog.at_level(logging.WARNING, logger=run_mod.__name__):
        client.get("/run/team/app/proxy/anything")

    assert len(recorder.created) == 1
    assert recorder.created[0]["commit"] is None
    assert recorder.created[0]["image"] == "sus-build:latest"
    assert "Ignoring invalid active-version commit" in caplog.text


def test_pod_manifest_passes_the_commit_to_the_entrypoint():
    """The entrypoint checks out GIT_COMMIT after cloning, and the label shows it."""
    mgr = object.__new__(RunPodManager)
    mgr._core = None
    mgr._namespace = "sus-workloads"
    mgr._cpu_request = "100m"
    mgr._cpu_limit = "500m"
    mgr._mem_request = "128Mi"
    mgr._mem_limit = "256Mi"

    pod = mgr._pod_manifest("run-team-app-1", "team", "app", "sus-build:latest", commit="abc1234")
    container = pod.spec.containers[0]
    env = {e.name: e.value for e in container.env if e.value is not None}

    assert env.get("GIT_COMMIT") == "abc1234"
    assert pod.metadata.labels.get("sus.dev/commit") == "abc1234"


def test_pod_manifest_without_a_commit_leaves_it_unset():
    mgr = object.__new__(RunPodManager)
    mgr._core = None
    mgr._namespace = "sus-workloads"
    mgr._cpu_request = "100m"
    mgr._cpu_limit = "500m"
    mgr._mem_request = "128Mi"
    mgr._mem_limit = "256Mi"

    pod = mgr._pod_manifest("run-team-app-1", "team", "app", "sus-build:latest")
    env = {e.name: e.value for e in pod.spec.containers[0].env if e.value is not None}

    assert "GIT_COMMIT" not in env
    assert "sus.dev/commit" not in (pod.metadata.labels or {})


def test_entrypoint_fallback_fetches_every_branch_before_checkout():
    """A commit published from a non-default branch must be reachable too."""
    script = (
        Path(__file__).resolve().parents[2] / "build-pod" / "run-entrypoint.sh"
    ).read_text()
    assert "fetch --unshallow origin" in script
    assert '"+refs/heads/*:refs/remotes/origin/*"' in script
