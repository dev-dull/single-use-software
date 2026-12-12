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
    restart_mod._pending.clear()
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


def test_create_restarts_apps_that_are_already_running(env):
    client, _, _, restarted = env
    assert _create(client()).status_code == 303
    assert restarted == [["sales/dashboard"]]


def test_rejected_create_keeps_the_chosen_apps_but_not_the_values(env):
    client, _, _, _ = env
    r = _create(client(), new_key=["bad-key", ""], other_apps="marketing/new-app")
    assert r.status_code == 400
    assert 'value="sales/dashboard" checked' in r.text
    assert 'value="sales/other" checked' not in r.text
    assert 'value="marketing/new-app"' in r.text and SECRET not in r.text


def test_rejected_edit_keeps_the_submitted_apps(env):
    client, _, store, restarted = env
    store.create("Thing", "", {"A_KEY": "1"}, ["sales/dashboard"])
    r = client().post("/credentials/thing", data={
        "display_name": "Thing", "new_key": ["bad-key"], "new_value": ["x"],
        "apps": ["sales/other"], "other_apps": "marketing/new-app"})
    assert r.status_code == 400
    assert 'value="sales/other" checked' in r.text
    assert 'value="sales/dashboard" checked' not in r.text
    assert 'value="marketing/new-app"' in r.text
    assert store.get("thing")["apps"] == ["sales/dashboard"] and restarted == []


def test_values_saved_but_index_failed_restarts_apps_and_says_so(env):
    client, core, store, restarted = env
    store.create("Thing", "", {"A_KEY": "old"}, ["sales/dashboard"])
    core.conflicts = 99
    r = client().post("/credentials/thing", data={
        "display_name": "Thing", "key": ["A_KEY"], "value": ["new"], "apps": ["sales/dashboard"]})
    assert r.status_code == 503
    assert "new values were saved" in r.text and "were restarted" in r.text
    assert restarted == [["sales/dashboard"]]


def test_edit_error_falls_back_to_the_list_when_the_credential_cannot_be_loaded(env, monkeypatch):
    client, _, store, _ = env
    store.create("Thing", "", {"A_KEY": "1"}, [])

    def boom(*_a, **_k):
        from kubernetes.client.rest import ApiException
        raise ApiException(status=500)

    monkeypatch.setattr(store, "update", boom)
    monkeypatch.setattr(store, "get", boom)
    r = client().post("/credentials/thing", data={"display_name": "Thing"})
    assert r.status_code == 502 and "cluster refused" in r.text


def test_delete_that_fails_part_way_restarts_apps(env):
    client, core, store, restarted = env
    store.create("Thing", "", {"A_KEY": "1"}, ["sales/dashboard"])
    core.conflicts = 99
    r = client().post("/credentials/thing/delete")
    assert "values were deleted" in r.text and restarted == [["sales/dashboard"]]


def test_api_cannot_change_or_replace_a_credential_the_page_manages(env):
    client, core, store, _ = env
    store.create("Thing", "", {"A_KEY": "original"}, ["sales/dashboard"])
    c = client()
    assert c.put("/api/secrets/thing", json={"data": {"A_KEY": "x"}}).status_code == 409
    assert c.delete("/api/secrets/thing").status_code == 409
    assert c.post("/api/secrets", json={"name": "thing", "data": {"A_KEY": "x"}}).status_code == 409
    assert core.value("thing", "A_KEY") == "original"
    assert store.get("thing")["apps"] == ["sales/dashboard"]
    # Secrets the page does not manage are unaffected.
    assert c.post("/api/secrets", json={"name": "plain", "data": {"K": "v"}}).status_code == 200
    assert c.delete("/api/secrets/plain").status_code == 200


def test_api_list_reports_a_permission_problem_clearly(env, monkeypatch):
    client, core, _, _ = env
    from kubernetes.client.rest import ApiException

    def forbidden(*_a, **_k):
        raise ApiException(status=403, reason="secret body here")

    monkeypatch.setattr(core, "read_namespaced_config_map", forbidden)
    monkeypatch.setattr(core, "read_namespaced_secret", lambda *a, **k: (_ for _ in ()).throw(ApiException(status=404)))
    r = client().get("/api/secrets")
    assert r.status_code == 502 and "not allowed" in r.json()["error"]
    assert "secret body" not in r.text


def test_rejected_create_keeps_chosen_apps_even_without_a_catalog(env, monkeypatch):
    client, _, _, _ = env
    monkeypatch.setattr(page, "_catalog_apps", lambda: [])
    r = _create(client(), new_key=["bad-key", ""])
    assert r.status_code == 400
    assert 'name="other_apps"' in r.text and 'value="sales/dashboard"' in r.text


def test_create_succeeds_even_if_the_index_cannot_be_read_back(env, monkeypatch):
    client, core, store, restarted = env
    real_create = store.create

    def create_then_break(*a, **k):
        name = real_create(*a, **k)
        monkeypatch.setattr(store, "get", lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
        return name

    monkeypatch.setattr(store, "create", create_then_break)
    r = _create(client())
    assert r.status_code == 303 and restarted == [["sales/dashboard"]]


def test_forms_carry_the_credential_id_and_a_stale_one_is_refused(env):
    client, core, store, _ = env
    store.create("Thing", "", {"A_KEY": "first"}, [])
    old_id = store.get("thing")["id"]
    c = client()
    assert f'name="credential_id" value="{old_id}"' in c.get("/credentials/thing").text
    assert f'name="credential_id" value="{old_id}"' in c.get("/credentials").text
    store.delete("thing")
    store.create("Thing", "", {"A_KEY": "second"}, [])
    r = c.post("/credentials/thing", data={
        "credential_id": old_id, "display_name": "Thing", "key": ["A_KEY"], "value": ["stale"],
        "apps": ["sales/dashboard"]})
    assert r.status_code == 409 and "replaced by another" in r.text
    # The form shown now is the new credential's, with its own (empty) app
    # list, not the old form's choices ready to be saved onto it.
    assert f'name="credential_id" value="{store.get("thing")["id"]}"' in r.text
    assert "checked" not in r.text
    c.post("/credentials/thing/delete", data={"credential_id": old_id})
    assert core.value("thing", "A_KEY") == "second"


def test_not_found_after_saved_values_still_restarts(env, monkeypatch):
    client, _, store, restarted = env
    from app.credentials import CredentialError

    def saved_then_index_gone(*_a, **_k):
        raise CredentialError("Credential not found.", status=404, affected=["sales/dashboard"])

    monkeypatch.setattr(store, "update", saved_then_index_gone)
    monkeypatch.setattr(store, "get", lambda *_: None)
    r = client().post("/credentials/thing", data={"display_name": "Thing"})
    assert restarted == [["sales/dashboard"]] and r.status_code == 404


def test_apps_waiting_for_a_restart_are_shown_and_can_be_retried(env, monkeypatch):
    client, _, _, restarted = env
    c = client()
    assert "have not been restarted" not in c.get("/credentials").text
    restart_mod._pending["sales/dashboard"] = None
    assert "sales/dashboard" in c.get("/credentials").text
    assert "have not been restarted" in c.get("/credentials").text

    r = c.post("/credentials/pending/restart")
    assert r.status_code == 200 and "Restarted: sales/dashboard" in r.text
    assert restarted == [["sales/dashboard"]]

    monkeypatch.setattr(restart_mod, "restart_run_pods", lambda apps: list(apps))
    r = c.post("/credentials/pending/restart")
    assert r.status_code == 502 and "Still could not restart" in r.text
    restart_mod._pending.clear()


def test_edit_controls_name_the_key_they_affect(env):
    client, _, store, _ = env
    store.create("Thing", "", {"DATABASE_URL": "x"}, [])
    body = client().get("/credentials/thing").text
    assert 'aria-label="New value for DATABASE_URL"' in body
    assert 'aria-label="Remove DATABASE_URL"' in body


def test_a_credential_can_be_named_restart_pending(env):
    client, core, store, restarted = env
    store.create("Restart Pending", "", {"A_KEY": "1"}, [])
    r = client().post("/credentials/restart-pending", data={
        "display_name": "Restart Pending", "key": ["A_KEY"], "value": ["2"]}, follow_redirects=False)
    assert r.status_code == 303 and core.value("restart-pending", "A_KEY") == "2"
