"""require_operator checks an explicit operator group when one is configured (#123)."""

import logging

import app.deps as deps
import pytest
from app.deps import get_operator_groups, resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.testclient import TestClient

_GUEST = UserIdentity(id="guest", display_name="Guest", groups=["guest"])
_ADMIN = UserIdentity(id="alice", display_name="Alice", groups=["admins", "default"])
_USER = UserIdentity(id="bob", display_name="Bob", groups=["default"])
_LOCAL = UserIdentity(id="local", display_name="Local Operator", groups=["default"])


@pytest.fixture
def client():
    def make(identity, groups):
        app.dependency_overrides[resolve_identity] = lambda: identity
        app.dependency_overrides[get_operator_groups] = lambda: frozenset(groups)
        return TestClient(app)
    yield make
    app.dependency_overrides.clear()


# A protected name is refused with 403 "protected" only after the gate has let
# the caller through, so it tells the two 403s apart without touching Kubernetes.
_PROBE = "/api/secrets/sus-git-token"


def _passes_gate(response):
    return response.status_code == 403 and "operator" not in response.text.lower()


def test_member_of_operator_group_passes(client):
    assert _passes_gate(client(_ADMIN, ["admins"]).get(_PROBE))


def test_logged_in_user_outside_the_group_is_refused(client):
    r = client(_USER, ["admins"]).get(_PROBE)
    assert r.status_code == 403 and "not in an operator group" in r.text
    assert "admins" in r.text
    assert client(_USER, ["admins"]).get("/setup").status_code == 403
    assert client(_USER, ["admins"]).post(
        "/api/secrets", json={"name": "x", "data": {"K": "v"}}).status_code == 403


def test_guest_is_refused_whatever_the_groups(client):
    for groups in ([], ["admins"], ["guest"]):
        r = client(_GUEST, groups).get(_PROBE)
        assert r.status_code == 403 and "operator authentication required" in r.text


def test_no_groups_configured_keeps_every_logged_in_user_an_operator(client):
    assert _passes_gate(client(_USER, []).get(_PROBE))
    assert _passes_gate(client(_LOCAL, []).get(_PROBE))  # single-user mode


def test_any_one_of_several_groups_is_enough(client):
    assert _passes_gate(client(_ADMIN, ["platform", "admins"]).get(_PROBE))


def test_denials_are_logged(client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.deps"):
        client(_USER, ["admins"]).get(_PROBE)
        client(_GUEST, ["admins"]).get(_PROBE)
    messages = [r.getMessage() for r in caplog.records]
    assert any("not in an operator group" in m and "'bob'" in m and _PROBE in m for m in messages)
    assert any("not logged in" in m for m in messages)


@pytest.mark.parametrize("config, expected", [
    ({}, set()),
    ({"identity_options": {}}, set()),
    ({"identity_options": {"operator_groups": ["admins", " ops ", ""]}}, {"admins", "ops"}),
    ({"identity_options": {"operator_groups": "admins, ops"}}, {"admins", "ops"}),
    ({"identity_options": {"operator_groups": None}}, set()),
])
def test_operator_groups_are_read_from_config(config, expected):
    assert deps._parse_operator_groups(config) == expected


def test_stand_in_group_is_not_membership(client):
    # The provider stated no groups; "default" is only a stand-in.
    nobody = UserIdentity(id="carol", display_name="Carol", groups=["default"], groups_asserted=False)
    r = client(nobody, ["default"]).get(_PROBE)
    assert r.status_code == 403 and "not in an operator group" in r.text
    # "default" never makes an operator, even when a provider states it:
    # every user holds it (and older self-registered accounts stored it).
    assert client(_USER, ["default"]).get(_PROBE).status_code == 403
    assert _passes_gate(client(_ADMIN, ["default", "admins"]).get(_PROBE))
    # With no operator groups configured the stand-in changes nothing.
    assert _passes_gate(client(nobody, []).get(_PROBE))


def test_default_is_dropped_from_configured_operator_groups(caplog):
    with caplog.at_level(logging.ERROR, logger="app.deps"):
        both = deps._parse_operator_groups({"identity_options": {"operator_groups": ["default", "admins"]}})
        only = deps._parse_operator_groups({"identity_options": {"operator_groups": ["default"]}})
    assert both == {"admins"}
    # Not empty: an empty set would make every logged-in user an operator.
    assert only and "default" not in only
    assert not deps.is_operator(_USER, only) and not deps.is_operator(_ADMIN, only)
    assert any("ignoring it" in r.getMessage() for r in caplog.records)


def test_message_for_an_unusable_configuration_has_no_placeholder(client):
    only_default = deps._parse_operator_groups({"identity_options": {"operator_groups": ["default"]}})
    r = client(_ADMIN, only_default).get(_PROBE)
    assert r.status_code == 403 and "no usable operator group" in r.text
    assert "\\u0000" not in r.text and "no-operator-group-configured" not in r.text


def test_protected_secret_refusals_are_logged(client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.routes.secrets"):
        client(_ADMIN, ["admins"]).get(_PROBE)
    messages = [r.getMessage() for r in caplog.records]
    assert any("platform-managed Secret 'sus-git-token'" in m and "GET " + _PROBE in m
               and "from testclient" in m for m in messages)
