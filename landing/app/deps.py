"""Shared FastAPI dependencies for SUS.

Housing the identity provider singleton and the ``resolve_identity``
dependency here (rather than in ``main``) lets routers depend on them
without importing ``main`` at decoration time, which would create a
circular import.
"""

from __future__ import annotations

import logging

from fastapi import Depends, HTTPException
from starlette.requests import Request

from .config import create_identity_provider, load_config
from .identity import IdentityProvider, UserIdentity

logger = logging.getLogger(__name__)

# Instantiated once at import time from the active configuration.
_config = load_config()
_identity_provider: IdentityProvider = create_identity_provider(_config)


def _parse_operator_groups(config: dict) -> frozenset[str]:
    """Read ``identity_options.operator_groups`` as a set of group names."""
    raw = (config.get("identity_options") or {}).get("operator_groups") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return frozenset(str(g).strip() for g in raw if str(g).strip())


_operator_groups: frozenset[str] = _parse_operator_groups(_config)


def get_operator_groups() -> frozenset[str]:
    """Groups whose members are operators. Empty: every logged-in user is."""
    return _operator_groups


def get_identity_provider() -> IdentityProvider:
    """Return the active identity provider (swappable at startup)."""
    return _identity_provider


async def resolve_identity(
    request: Request,
    provider: IdentityProvider = Depends(get_identity_provider),
) -> UserIdentity:
    """Resolve the calling user's identity and stash it on ``request.state``.

    Stashing on ``request.state`` lets non-dependency code (e.g. analytics
    middleware) reuse the resolved identity instead of re-resolving.
    """
    identity = await provider.resolve(request)
    request.state.identity = identity
    return identity


def _is_guest(identity: UserIdentity) -> bool:
    """True for an unauthenticated caller.

    Both ``ProxyHeaderProvider`` and ``LocalDatabaseProvider`` represent an
    anonymous request as ``id="guest"`` with ``groups=["guest"]``.
    """
    return identity.id == "guest" or "guest" in (identity.groups or ())


def is_operator(identity: UserIdentity, operator_groups: frozenset[str]) -> bool:
    """True if *identity* is an operator under the configured groups."""
    if _is_guest(identity):
        return False
    if not operator_groups:
        return True
    # A stand-in group (the provider stated none) is not proof of membership,
    # even if an operator group happens to share its name.
    asserted = (identity.groups or ()) if identity.groups_asserted else ()
    return bool(operator_groups.intersection(asserted))


async def require_operator(
    request: Request,
    identity: UserIdentity = Depends(resolve_identity),
    operator_groups: frozenset[str] = Depends(get_operator_groups),
) -> UserIdentity:
    """Require an operator identity.

    Build/run pods call the platform API directly, bypassing the forward-auth
    proxy, so they resolve to the anonymous ``guest`` identity. Routes that
    manage cluster credentials depend on this to reject those (and any other
    unauthenticated) callers.

    When ``identity_options.operator_groups`` is set, the caller must also
    belong to one of those groups, so an ordinary logged-in user is not an
    operator (#123). With no groups configured every logged-in user is one.
    In single-user / no-auth deployments every request is the local operator
    and no groups are configured, so this is a no-op there by design.
    """
    if _is_guest(identity):
        _log_denied(request, identity, "not logged in")
        raise HTTPException(
            status_code=403, detail="operator authentication required"
        )
    if not is_operator(identity, operator_groups):
        _log_denied(request, identity, "not in an operator group")
        raise HTTPException(
            status_code=403,
            detail=(
                "operator access required: your account is not in an operator "
                "group (" + ", ".join(sorted(operator_groups)) + ")"
            ),
        )
    return identity


def _log_denied(request: Request, identity: UserIdentity, reason: str) -> None:
    """Record a refused operator request: useful for spotting probing and
    misconfiguration (#123)."""
    client = request.client.host if request.client else "unknown"
    logger.warning(
        "Operator access denied (%s): user=%r %s %s from %s",
        reason, identity.id, request.method, request.url.path, client,
    )
