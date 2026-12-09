"""Saving setup values triggers a catalog sync off the event loop."""

import app.repo_sync as repo_sync
import app.routes.setup as setup_mod
from app.deps import resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.testclient import TestClient

_OPERATOR = UserIdentity(id="local", display_name="Local Operator", groups=["default"])


def teardown_function(_):
    app.dependency_overrides.clear()


def test_saving_repo_url_syncs_and_redirects(monkeypatch):
    saved, synced = [], []

    class FakeRepoConfig:
        def set_url(self, url):
            saved.append(url)

    async def fake_sync_now():
        synced.append(True)

    monkeypatch.setattr(setup_mod, "_get_repo_config_mgr", lambda: FakeRepoConfig())
    monkeypatch.setattr(repo_sync, "sync_now", fake_sync_now)
    monkeypatch.setenv("SUS_GIT_REPO_URL", "")  # the handler overwrites it
    app.dependency_overrides[resolve_identity] = lambda: _OPERATOR

    r = TestClient(app).post("/setup/repo-url", data={"repo_url": "https://example.test/r.git"},
                             follow_redirects=False)
    assert r.status_code == 303
    assert saved == ["https://example.test/r.git"]
    assert synced == [True]
