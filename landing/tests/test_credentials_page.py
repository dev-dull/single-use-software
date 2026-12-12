"""Credentials page: operator-only, POST-only changes, and never a value shown."""

import app.credential_restart as restart_mod
import app.routes.credentials as page
import app.routes.secrets as secrets_mod
import pytest
from app.credentials import CredentialStore
from app.deps import get_operator_groups, resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.testclient import TestClient

from tests.fake_k8s import FakeCore

_GUEST = UserIdentity(id="guest", display_name="Guest", groups=["guest"])
_ADMIN = UserIdentity(id="alice", display_name="Alice", groups=["admins"])
_USER = UserIdentity(id="bob", display_name="Bob", groups=["default"])

SECRET = "postgres://user:hunter2@db/prod"


@pytest.fixture
def env(monkeypatch):
    core = FakeCore()
    store = CredentialStore(core=core, namespace="sus-workloads")
    restarted = []
    monkeypatch.setattr(page, "_get_store", lambda: store)
    monkeypatch.setattr(page, "_catalog_apps", lambda: ["sales/dashboard", "sales/other"])
    monkeypatch.setattr(restart_mod, "restart_run_pods",
                        lambda apps: restarted.append(list(apps)) or [])
    monkeypatch.setattr(secrets_mod, "_get_core", lambda: core)

    def client(identity=_ADMIN, groups=("admins",)):
        app.dependency_overrides[resolve_identity] = lambda: identity
        app.dependency_overrides[get_operator_groups] = lambda: frozenset(groups)
        return TestClient(app)

    yield client, core, store, restarted
    app.dependency_overrides.clear()


def _create(client, **extra):
    data = {"display_name": "Sales Database", "description": "prod",
            "new_key": ["DATABASE_URL", ""], "new_value": [SECRET, ""],
            "apps": ["sales/dashboard"], "other_apps": ""}
    data.update(extra)
    return client.post("/credentials", data=data, follow_redirects=False)


def test_guests_and_non_operators_are_refused_everywhere(env):
    client, core, store, _ = env
    store.create("Thing", "", {"A_KEY": "1"}, [])
    for identity in (_GUEST, _USER):
        c = client(identity)
        assert c.get("/credentials").status_code == 403
        assert c.get("/credentials/thing").status_code == 403
        assert c.post("/credentials", data={"display_name": "x"}).status_code == 403
        assert c.post("/credentials/thing", data={"display_name": "x"}).status_code == 403
        assert c.post("/credentials/thing/delete").status_code == 403
    assert core.value("thing", "A_KEY") == "1"


def test_create_then_list_and_edit_never_show_the_value(env):
    client, core, store, _ = env
    c = client()
    r = _create(c)
    assert r.status_code == 303 and r.headers["location"] == "/credentials?saved=created"
    assert core.value("sales-database", "DATABASE_URL") == SECRET

    for url in ("/credentials", "/credentials?saved=created", "/credentials/sales-database"):
        body = c.get(url).text
        assert "DATABASE_URL" in body and "Sales Database" in body
        assert SECRET not in body and "hunter2" not in body


def test_create_with_a_problem_reports_it_without_echoing_values(env):
    client, core, _, _ = env
    r = _create(client(), new_key=["bad-key", ""])
    assert r.status_code == 400
    assert "not a valid name" in r.text and "Sales Database" in r.text
    assert SECRET not in r.text and core.secrets == {}

    _create(client())
    r = _create(client())
    assert r.status_code == 409 and "already exists" in r.text and SECRET not in r.text


def test_cluster_errors_are_reported_generically(env):
    client, core, _, _ = env
    from kubernetes.client.rest import ApiException
    core.fail_secret_write = ApiException(status=403, reason=f"forbidden {SECRET}")
    r = _create(client())
    assert r.status_code == 502 and "cluster refused" in r.text and SECRET not in r.text


def test_edit_keeps_empty_fields_replaces_typed_ones_and_restarts_apps(env):
    client, core, store, restarted = env
    store.create("Thing", "", {"KEEP": "old", "CHANGE": "old", "DROP": "old"}, ["sales/dashboard"])
    r = client().post("/credentials/thing", data={
        "display_name": "Thing", "description": "",
        "key": ["CHANGE", "DROP", "KEEP"], "value": ["new", "ignored", ""],
        "remove": ["DROP"],
        "new_key": ["ADDED"], "new_value": ["x"],
        "apps": ["sales/dashboard"], "other_apps": "marketing/new-app",
    }, follow_redirects=False)
    assert r.status_code == 303
    assert core.value("thing", "KEEP") == "old" and core.value("thing", "CHANGE") == "new"
    assert core.value("thing", "ADDED") == "x" and "DROP" not in core.secrets["thing"]["data"]
    assert store.get("thing")["apps"] == ["marketing/new-app", "sales/dashboard"]
    assert restarted == [["marketing/new-app", "sales/dashboard"]]


def test_edit_reports_apps_that_could_not_be_restarted(env, monkeypatch):
    client, _, store, _ = env
    store.create("Thing", "", {"A_KEY": "1"}, ["sales/dashboard"])
    monkeypatch.setattr(restart_mod, "restart_run_pods", lambda apps: ["sales/dashboard"])
    r = client().post("/credentials/thing", data={
        "display_name": "Thing", "key": ["A_KEY"], "value": ["2"], "apps": ["sales/dashboard"]})
    assert r.status_code == 200
    assert "Credential saved." in r.text and "Could not restart: sales/dashboard" in r.text


def test_edit_of_unknown_credential_is_404(env):
    client, _, _, _ = env
    assert client().get("/credentials/nope").status_code == 404
    assert client().post("/credentials/nope", data={"display_name": "x"}).status_code == 404


def test_delete(env):
    client, core, store, restarted = env
    store.create("Thing", "", {"A_KEY": "1"}, ["sales/dashboard"])
    r = client().post("/credentials/thing/delete", follow_redirects=False)
    assert r.status_code == 303 and "thing" not in core.secrets
    assert restarted == [["sales/dashboard"]]


def test_platform_secrets_cannot_be_reached_through_the_page(env):
    client, core, _, _ = env
    core.add_secret("sus-git-token", GIT_TOKEN="platform")
    c = client()
    assert c.get("/credentials/sus-git-token").status_code == 404
    assert c.post("/credentials/sus-git-token", data={
        "display_name": "x", "new_key": ["A_KEY"], "new_value": ["pwned"]}).status_code == 404
    c.post("/credentials/sus-git-token/delete")
    assert core.value("sus-git-token", "GIT_TOKEN") == "platform"
    assert set(core.secrets["sus-git-token"]["data"]) == {"GIT_TOKEN"}


@pytest.mark.parametrize("headers, allowed", [
    ({}, True),                                            # non-browser client
    ({"sec-fetch-site": "same-origin"}, True),
    ({"sec-fetch-site": "none"}, True),
    ({"sec-fetch-site": "cross-site"}, False),
    ({"sec-fetch-site": "same-site"}, False),
    ({"origin": "http://testserver"}, True),
    ({"origin": "https://evil.example"}, False),
    ({"origin": "null"}, False),
])
def test_cross_site_posts_are_refused(env, headers, allowed):
    client, core, _, _ = env
    r = client().post("/credentials", headers=headers, follow_redirects=False, data={
        "display_name": "Thing", "new_key": ["A_KEY"], "new_value": ["1"]})
    assert (r.status_code == 303) is allowed
    assert ("thing" in core.secrets) is allowed
    # Reading the page is not blocked by these headers.
    assert client().get("/credentials", headers=headers).status_code == 200


def test_api_never_returns_values_and_lists_from_the_index(env):
    client, core, store, _ = env
    store.create("Thing", "", {"A_KEY": SECRET}, ["sales/dashboard"])
    core.add_secret("sus-git-token", GIT_TOKEN="platform")
    c = client()
    r = c.get("/api/secrets/thing?values=true")
    assert r.status_code == 200 and r.json()["keys"] == ["A_KEY"]
    assert "data" not in r.json() and SECRET not in r.text
    listed = c.get("/api/secrets")
    assert listed.status_code == 200
    assert listed.json() == [{"name": "thing", "keys": ["A_KEY"], "apps": ["sales/dashboard"]}]
