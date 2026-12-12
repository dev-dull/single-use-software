"""The run route's static-file fallback must not serve files outside the app (#120).

The requested path, team and app slug are all attacker-controlled, and build/run
pods can reach this route as anonymous guests. The landing pod holds the
platform's credentials (the clone's .git/config carries the git token; the
service-account token is on disk), so an escape is an app→platform escalation.
"""

import os

import app.repo_sync as repo_sync
import app.routes.run as run_mod
import pytest
from app.deps import resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.testclient import TestClient

_GUEST = UserIdentity(id="guest", display_name="Guest", groups=["guest"])


class _NoStore:
    def get(self, _team, _app):
        return None


class _NoRunPods:
    def find_run_pod(self, _team, _app, **_kwargs):
        return None

    def create_run_pod(self, **_kwargs):
        raise AssertionError("must not create a run pod for an unsafe name")


@pytest.fixture
def client(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    (clone / "team" / "app" / "assets").mkdir(parents=True)
    (clone / "team" / "app" / "index.html").write_text("INDEX")
    (clone / "team" / "app" / "assets" / "site.css").write_text("CSS")
    (clone / "team" / "app" / ".env").write_text("APP-DOTFILE")
    (clone / "team" / "other").mkdir()
    (clone / "team" / "other" / "private.txt").write_text("OTHER-APP")
    (clone / ".git").mkdir()
    (clone / ".git" / "config").write_text("url = https://x-access-token:TOKEN@host/r.git")
    (clone / "root-secret.txt").write_text("CLONE-ROOT")
    (tmp_path / "outside.txt").write_text("OUTSIDE-CLONE")
    os.symlink(tmp_path / "outside.txt", clone / "team" / "app" / "link.txt")

    monkeypatch.setattr(repo_sync, "APPS_DIR", clone)
    monkeypatch.setattr(run_mod, "_get_published_store", lambda: _NoStore())
    monkeypatch.setattr(run_mod, "_get_run_pod_mgr", lambda: _NoRunPods())
    monkeypatch.delenv("SUS_BUILD_IMAGE", raising=False)
    app.dependency_overrides[resolve_identity] = lambda: _GUEST
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_serves_files_inside_the_app(client):
    assert client.get("/run/team/app/proxy/").text == "INDEX"
    assert client.get("/run/team/app/proxy/index.html").text == "INDEX"
    assert client.get("/run/team/app/proxy/assets/site.css").text == "CSS"


@pytest.mark.parametrize("path", [
    "..%2f..%2froot-secret.txt",            # encoded ../ — the reported hole
    "%2e%2e/%2e%2e/root-secret.txt",        # encoded dots
    "..%2f..%2f.git/config",                # the token-bearing git config
    "..%2fother/private.txt",               # another app's files
    "assets/..%2f..%2f..%2froot-secret.txt",
    "..%2f..%2f..%2foutside.txt",           # outside the clone entirely
    "%2fetc%2fhosts",                       # absolute path
    "assets%2f..%2f..%2fother%2fprivate.txt",
])
def test_traversal_in_path_is_not_served(client, path):
    r = client.get(f"/run/team/app/proxy/{path}")
    assert r.status_code == 503
    for secret in ("CLONE-ROOT", "TOKEN", "OTHER-APP", "OUTSIDE-CLONE", "localhost"):
        assert secret not in r.text


@pytest.mark.parametrize("team, slug, path", [
    (".git", ".", "config"),                # team/app segments walking the tree
    ("%2e%2e", "team", "app/index.html"),
    ("team", "%2e%2e", "root-secret.txt"),
    ("team", ".", "other/private.txt"),
])
def test_traversal_in_team_or_app_is_not_served(client, team, slug, path):
    r = client.get(f"/run/{team}/{slug}/proxy/{path}")
    assert r.status_code in (404, 503)
    for secret in ("CLONE-ROOT", "TOKEN", "OTHER-APP", "INDEX"):
        assert secret not in r.text


def test_name_check_is_exact():
    # "$" would also match before a trailing newline; the check must not.
    assert run_mod._app_dir("team\n", "app") is None
    assert run_mod._app_dir("team", "app\n") is None
    assert run_mod._app_dir("team", "app") is not None


def test_dotfiles_are_not_served(client):
    r = client.get("/run/team/app/proxy/.env")
    assert r.status_code == 503 and "APP-DOTFILE" not in r.text


def test_symlink_out_of_the_app_is_not_served(client):
    # An app's repo can contain a committed symlink; it must not be followed
    # out of the app directory.
    r = client.get("/run/team/app/proxy/link.txt")
    assert r.status_code == 503 and "OUTSIDE-CLONE" not in r.text


def test_helper_rejects_nul_bytes(tmp_path):
    (tmp_path / "index.html").write_text("x")
    assert run_mod._static_file(tmp_path, "index.html\x00.png") is None


@pytest.mark.parametrize("make_link", [
    # The app directory itself is a link to the clone's .git directory.
    lambda clone: os.symlink("../.git", clone / "team" / "leak"),
    # The team directory is a link, so "leak" below it is really .git.
    lambda clone: (os.symlink(".", clone / "linkteam"), os.symlink(".git", clone / "leak")),
])
def test_symlinked_app_root_is_not_served(client, tmp_path, make_link):
    clone = tmp_path / "clone"
    make_link(clone)
    for url in ("/run/team/leak/proxy/config", "/run/linkteam/leak/proxy/config",
                "/run/linkteam/team/proxy/app/index.html"):
        r = client.get(url)
        assert r.status_code == 503, url
        assert "TOKEN" not in r.text and "INDEX" not in r.text


def test_symlinked_team_directory_is_not_an_app_root(client, tmp_path):
    clone = tmp_path / "clone"
    os.symlink("team", clone / "alias")
    assert run_mod._app_dir("alias", "app") is None
    assert run_mod._app_dir("team", "app") == (clone / "team" / "app").resolve()


def test_symlink_loop_falls_through(client, tmp_path):
    # Path.resolve() raises RuntimeError on a loop before Python 3.13.
    os.symlink("loop", tmp_path / "clone" / "team" / "app" / "loop")
    assert client.get("/run/team/app/proxy/loop").status_code == 503
    assert client.get("/run/team/app/proxy/loop/x").status_code == 503
