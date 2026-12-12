"""Unit tests for ProxyHeaderProvider trust + header parsing.

Security-sensitive: verifies that identity headers are honoured only from a
trusted proxy peer and ignored (forge-proof) from anywhere else.
"""

import asyncio

from starlette.requests import Request

from app.identity import ProxyHeaderProvider


def _request(client_ip: str, headers: dict[str, str]) -> Request:
    """Build a minimal ASGI Request with a fixed peer IP and headers."""
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in headers.items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
        "client": (client_ip, 54321),
    }
    return Request(scope)


def _resolve(provider: ProxyHeaderProvider, request: Request):
    return asyncio.run(provider.resolve(request))


TRUSTED = ["10.42.0.0/16"]


def test_honors_remote_headers_from_trusted_peer():
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)
    req = _request(
        "10.42.0.5",
        {
            "Remote-User": "alice",
            "Remote-Name": "Alice Example",
            "Remote-Groups": "admins, default",
        },
    )
    identity = _resolve(provider, req)
    assert identity.id == "alice"
    assert identity.display_name == "Alice Example"
    assert list(identity.groups) == ["admins", "default"]


def test_ignores_forged_headers_from_untrusted_peer():
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)
    # A workload pod outside the trusted range trying to impersonate admin.
    req = _request("192.168.1.50", {"Remote-User": "admin"})
    identity = _resolve(provider, req)
    assert identity.id == "guest"
    assert identity.groups == ["guest"]


def test_forwarded_style_reads_x_forwarded_headers():
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED, header_style="forwarded")
    req = _request(
        "10.42.0.9",
        {"X-Forwarded-User": "bob", "X-Forwarded-Groups": "default"},
    )
    identity = _resolve(provider, req)
    assert identity.id == "bob"
    assert list(identity.groups) == ["default"]


def test_header_families_are_never_mixed():
    # The forward-auth rule overwrites only the Remote-* family, so anything
    # in X-Forwarded-* is what the client sent. A user with no groups must not
    # be able to claim one through it (it would make them an operator, #123).
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)  # "remote" style
    for remote_groups in ({}, {"Remote-Groups": ""}):
        req = _request("10.42.0.5", {
            "Remote-User": "mallory", **remote_groups,
            "X-Forwarded-Groups": "admins", "X-Forwarded-Name": "Root",
        })
        identity = _resolve(provider, req)
        assert identity.id == "mallory"
        assert list(identity.groups) == ["default"]
        assert identity.display_name == "mallory"

    # No Remote-User at all: an X-Forwarded-User does not log anyone in.
    req = _request("10.42.0.5", {"X-Forwarded-User": "admin", "X-Forwarded-Groups": "admins"})
    assert _resolve(provider, req).id == "guest"

    # And the other way round.
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED, header_style="forwarded")
    req = _request("10.42.0.5", {"X-Forwarded-User": "mallory", "Remote-Groups": "admins"})
    assert list(_resolve(provider, req).groups) == ["default"]


def test_unknown_header_style_is_refused():
    import pytest

    with pytest.raises(ValueError):
        ProxyHeaderProvider(trusted_proxies=TRUSTED, header_style="nope")


def test_trusted_peer_without_headers_is_guest():
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)
    req = _request("10.42.0.5", {})
    identity = _resolve(provider, req)
    assert identity.id == "guest"


def test_no_trusted_proxies_honors_headers_open_mode():
    # Back-compat: with no trust anchor configured, headers are honoured from
    # any peer (and a warning is logged).
    provider = ProxyHeaderProvider(trusted_proxies=[])
    req = _request("203.0.113.7", {"Remote-User": "carol"})
    identity = _resolve(provider, req)
    assert identity.id == "carol"


def test_bare_host_ip_trusted_proxy():
    # A single host address (no CIDR suffix) is treated as a /32.
    provider = ProxyHeaderProvider(trusted_proxies=["10.43.0.10"])
    trusted = _resolve(provider, _request("10.43.0.10", {"Remote-User": "dana"}))
    assert trusted.id == "dana"
    untrusted = _resolve(provider, _request("10.43.0.11", {"Remote-User": "dana"}))
    assert untrusted.id == "guest"


def test_missing_groups_are_marked_as_a_stand_in():
    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)
    bare = _resolve(provider, _request("10.42.0.5", {"Remote-User": "carol"}))
    assert list(bare.groups) == ["default"] and bare.groups_asserted is False
    stated = _resolve(provider, _request(
        "10.42.0.5", {"Remote-User": "carol", "Remote-Groups": "default"}))
    assert list(stated.groups) == ["default"] and stated.groups_asserted is True


def test_other_header_family_from_a_trusted_proxy_is_warned_about_once(caplog):
    import logging

    provider = ProxyHeaderProvider(trusted_proxies=TRUSTED)
    with caplog.at_level(logging.WARNING, logger="app.identity"):
        for _ in range(3):
            identity = _resolve(provider, _request("10.42.0.5", {"X-Forwarded-User": "bob"}))
            assert identity.id == "guest"
    warnings = [r for r in caplog.records if "header_style" in r.getMessage()]
    assert len(warnings) == 1 and "forwarded" in warnings[0].getMessage()
