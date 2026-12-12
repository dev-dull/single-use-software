"""Secrets API — manage K8s secrets in the workloads namespace.

Operator-only. Every route is gated behind ``require_operator`` so that
build/run pods — which call the platform API directly and therefore resolve
to the anonymous ``guest`` identity — cannot read or mutate cluster secrets
(app→platform privilege escalation, see #79). As defence in depth, a denylist
of platform-owned secrets is never listed, read, or mutated through this API
regardless of caller (this is what protects those credentials in single-user /
open-proxy modes, where a pod can appear authenticated).
"""

from __future__ import annotations

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from ..api_key import SECRET_NAME as _API_KEY_SECRET
from ..deps import require_operator
from ..git_token import SECRET_NAME as _GIT_TOKEN_SECRET

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/secrets", dependencies=[Depends(require_operator)])

_core: client.CoreV1Api | None = None

# Platform-owned secrets that must never be exposed or mutated through this
# generic API, even to an authenticated operator. Sourced from the managers
# that own them so a rename can't silently un-protect them. Extend via the
# ``SUS_PROTECTED_SECRETS`` env var (comma-separated).
_DEFAULT_PROTECTED_SECRETS = frozenset({
    _GIT_TOKEN_SECRET,
    _API_KEY_SECRET,
})


def _protected_secrets() -> frozenset[str]:
    extra = {
        s.strip()
        for s in os.environ.get("SUS_PROTECTED_SECRETS", "").split(",")
        if s.strip()
    }
    return _DEFAULT_PROTECTED_SECRETS | extra


def _is_protected(name: str) -> bool:
    return name in _protected_secrets()


def _protected_response(request: Request, name: str) -> JSONResponse:
    # Worth seeing in the log: in single-user and open-proxy modes this
    # denylist is the only thing between a caller and the platform's own
    # Secrets (#123).
    peer = request.client.host if request.client else "unknown"
    logger.warning(
        "Refused access to platform-managed Secret %r: %s %s from %s",
        name, request.method, request.url.path, peer,
    )
    return JSONResponse(
        {"error": "Secret is platform-managed and not accessible via this API"},
        status_code=403,
    )


def _store():
    from ..credentials import CredentialStore

    return CredentialStore(core=_get_core(), namespace=_namespace())


def _managed_response() -> JSONResponse:
    return JSONResponse(
        {"error": "This credential is managed on the Credentials page; change it there"},
        status_code=409,
    )


async def _is_managed(name: str) -> bool:
    """True if *name* is a credential the Credentials page owns.

    Those carry app bindings. Changing or replacing one here would skip the
    binding decision and the restart of the apps that use it.
    """
    return await asyncio.to_thread(_store().is_managed, name)


def _get_core() -> client.CoreV1Api:
    global _core
    if _core is None:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        _core = client.CoreV1Api()
    return _core


def _namespace() -> str:
    return os.environ.get("SUS_WORKLOADS_NAMESPACE", "sus-workloads")


@router.get("")
async def list_secrets() -> JSONResponse:
    """List credentials (names and key names; values are never exposed).

    Read from the platform's credential index, so the landing service account
    does not need ``list`` on Secrets (#149).
    """
    try:
        # Several Kubernetes reads: keep them off the event loop.
        credentials = await asyncio.to_thread(_store().list)
        return JSONResponse([
            {"name": c["name"], "keys": c["keys"], "apps": c["apps"]}
            for c in credentials if not _is_protected(c["name"])
        ])
    except ApiException as exc:
        if exc.status == 403:
            logger.error("Kubernetes refused the landing app access to credentials")
            return JSONResponse(
                {"error": "The landing app's service account is not allowed to read "
                          "credentials in the workloads namespace. Check the chart's RBAC."},
                status_code=502,
            )
        logger.error("Failed to list secrets: Kubernetes status %s", exc.status)
        return JSONResponse({"error": "Failed to list secrets"}, status_code=500)
    except Exception as exc:
        logger.error("Failed to list secrets: %s", type(exc).__name__)
        return JSONResponse({"error": "Failed to list secrets"}, status_code=500)


@router.get("/{name}")
async def get_secret(request: Request, name: str) -> JSONResponse:
    """Get a secret's metadata: its key names, never its values.

    No route returns a stored value. An app receives a credential as
    environment variables once an operator allows it on the Credentials page.
    """
    if _is_protected(name):
        return _protected_response(request, name)
    try:
        core = _get_core()
        secret = core.read_namespaced_secret(name, _namespace())
        return JSONResponse({
            "name": secret.metadata.name,
            "keys": list(secret.data.keys()) if secret.data else [],
            "created": secret.metadata.creation_timestamp.isoformat() if secret.metadata.creation_timestamp else None,
        })
    except ApiException as exc:
        if exc.status == 404:
            return JSONResponse({"error": "Secret not found"}, status_code=404)
        raise


@router.post("")
async def create_secret(request: Request) -> JSONResponse:
    """Create a new secret. Body: {"name": "...", "data": {"KEY": "value"}}"""
    try:
        body = await request.json()
        name = body.get("name", "").strip()
        data = body.get("data", {})

        if not name:
            return JSONResponse({"error": "Name is required"}, status_code=400)
        if _is_protected(name):
            return _protected_response(request, name)
        if not data:
            return JSONResponse({"error": "At least one key-value pair is required"}, status_code=400)
        if await _is_managed(name):
            return _managed_response()

        core = _get_core()
        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(name=name, namespace=_namespace()),
            string_data=data,
            type="Opaque",
        )
        core.create_namespaced_secret(_namespace(), secret)
        return JSONResponse({"status": "created", "name": name})
    except ApiException as exc:
        if exc.status == 409:
            return JSONResponse({"error": "Secret already exists"}, status_code=409)
        logger.exception("Failed to create secret")
        return JSONResponse({"error": "Failed to create secret"}, status_code=500)


@router.put("/{name}")
async def update_secret(name: str, request: Request) -> JSONResponse:
    """Update a secret's data. Body: {"data": {"KEY": "value"}}"""
    if _is_protected(name):
        return _protected_response(request, name)
    try:
        body = await request.json()
        data = body.get("data", {})

        if not data:
            return JSONResponse({"error": "At least one key-value pair is required"}, status_code=400)
        if await _is_managed(name):
            return _managed_response()

        core = _get_core()
        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(name=name, namespace=_namespace()),
            string_data=data,
            type="Opaque",
        )
        core.replace_namespaced_secret(name, _namespace(), secret)
        return JSONResponse({"status": "updated", "name": name})
    except ApiException as exc:
        if exc.status == 404:
            return JSONResponse({"error": "Secret not found"}, status_code=404)
        logger.exception("Failed to update secret")
        return JSONResponse({"error": "Failed to update secret"}, status_code=500)


@router.delete("/{name}")
async def delete_secret(request: Request, name: str) -> JSONResponse:
    """Delete a secret."""
    if _is_protected(name):
        return _protected_response(request, name)
    try:
        if await _is_managed(name):
            return _managed_response()
        core = _get_core()
        core.delete_namespaced_secret(name, _namespace())
        return JSONResponse({"status": "deleted", "name": name})
    except ApiException as exc:
        if exc.status == 404:
            return JSONResponse({"error": "Secret not found"}, status_code=404)
        logger.exception("Failed to delete secret")
        return JSONResponse({"error": "Failed to delete secret"}, status_code=500)
