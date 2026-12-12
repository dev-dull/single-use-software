"""Self-registration cannot grant itself groups (they decide who is an operator)."""

import app.deps as deps
import pytest
from app.identity import LocalDatabaseProvider
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def local(tmp_path, monkeypatch):
    provider = LocalDatabaseProvider(db_path=str(tmp_path / "users.db"))
    monkeypatch.setattr(deps, "_identity_provider", provider)
    monkeypatch.setattr(deps, "_operator_groups", frozenset({"admins"}))
    return provider, TestClient(app)


def _register(client, name, groups=None, cookies=None):
    body = {"username": name, "password": "pw-" + name}
    if groups is not None:
        body["groups"] = groups
    return client.post("/auth/register", json=body, cookies=cookies or {})


def test_self_registration_cannot_choose_groups(local):
    provider, client = local
    r = _register(client, "mallory", ["admins"])
    assert r.status_code == 201 and r.json()["groups"] == ["default"]
    token = provider.authenticate("mallory", "pw-mallory")
    assert client.get("/setup", cookies={"sus_session": token}).status_code == 403


def test_operator_can_create_an_account_with_groups(local):
    provider, client = local
    provider.create_user("root", "pw-root", "Root", ["admins"])
    token = provider.authenticate("root", "pw-root")
    r = _register(client, "newadmin", ["admins"], cookies={"sus_session": token})
    assert r.status_code == 201 and r.json()["groups"] == ["admins"]


def test_ordinary_user_cannot_grant_groups(local):
    provider, client = local
    provider.create_user("bob", "pw-bob", "Bob", ["default"])
    token = provider.authenticate("bob", "pw-bob")
    r = _register(client, "friend", ["admins"], cookies={"sus_session": token})
    assert r.json()["groups"] == ["default"]


def test_self_registered_default_is_not_operator_even_if_default_is_an_operator_group(local, monkeypatch):
    provider, client = local
    monkeypatch.setattr(deps, "_operator_groups", frozenset({"default"}))
    # An account from before this change, stored with a real "default" group.
    provider.create_user("old", "pw-old", "Old", ["default"])
    old_token = provider.authenticate("old", "pw-old")
    assert client.get("/setup", cookies={"sus_session": old_token}).status_code == 403
    assert _register(client, "mallory").json()["groups"] == ["default"]
    token = provider.authenticate("mallory", "pw-mallory")
    assert client.get("/setup", cookies={"sus_session": token}).status_code == 403
    # Ordinary access still works: the stand-in group is there.
    me = client.get("/auth/me", cookies={"sus_session": token}).json()
    assert me["groups"] == ["default"]


def test_first_operator_is_created_from_the_command_line(local, monkeypatch, capsys):
    import app.create_user as cli

    provider, client = local
    monkeypatch.setattr(cli, "create_identity_provider", lambda _cfg: provider)
    monkeypatch.setenv("SUS_NEW_USER_PASSWORD", "pw-root")
    assert cli.main(["root", "--groups", "admins"]) == 0
    assert "admins" in capsys.readouterr().out
    token = provider.authenticate("root", "pw-root")
    assert client.get("/setup", cookies={"sus_session": token}).status_code == 200

    monkeypatch.delenv("SUS_NEW_USER_PASSWORD")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    assert cli.main(["nopass"]) == 1          # no terminal, no password
    monkeypatch.setenv("SUS_NEW_USER_PASSWORD", "x")
    assert cli.main(["root"]) == 1            # duplicate username


def test_command_refuses_other_identity_providers(monkeypatch):
    import app.create_user as cli
    from app.identity import SingleUserProvider

    monkeypatch.setattr(cli, "create_identity_provider", lambda _cfg: SingleUserProvider())
    assert cli.main(["x"]) == 2
