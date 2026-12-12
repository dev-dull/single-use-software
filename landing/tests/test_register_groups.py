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
