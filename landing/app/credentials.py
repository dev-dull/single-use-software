"""User credentials: Kubernetes Secrets plus a platform-owned index.

A *credential* is a named set of key/value pairs (a database URL, an API key)
that an operator adds on the Credentials page and binds to the apps allowed to
use it. Each one is an Opaque Secret in the workloads namespace. Everything
that is not secret (display name, description, which apps may use it) lives in
one ConfigMap, so the platform never has to list Secrets and never has to
read a value to show the page.

Values only ever travel inwards: nothing here returns one.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets as _secrets
import threading
from typing import Any

from kubernetes import client, config
from kubernetes.client.rest import ApiException

logger = logging.getLogger(__name__)

INDEX_CONFIGMAP = "sus-credentials"
INDEX_KEY = "index.json"
CREDENTIAL_LABEL = "sus.dev/credential"

# The starter pack's Credential Manager app kept its own index Secret and
# stored display metadata as marker keys inside each credential's Secret.
LEGACY_INDEX_SECRET = "cred-mgr-index"
LEGACY_NAME_PREFIX = "_dn_"
LEGACY_DESCRIPTION_PREFIX = "_ds_"

_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_APP_PART_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")

# Keys become environment variables in the app's pods, so they must not
# replace anything the platform or the container itself relies on.
_RESERVED_KEYS = frozenset({
    "PATH", "HOME", "USER", "SHELL", "PWD", "HOSTNAME", "LANG", "TERM", "TZ",
    "USER_ID", "PYTHONPATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "NODE_OPTIONS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "DISABLE_AUTOUPDATER",  # set by the build pod's entrypoint
})
_RESERVED_PREFIXES = ("SUS_", "APP_", "GIT_", "ANTHROPIC_", "CLAUDE_", "KUBERNETES_")

MAX_KEYS = 64
MAX_KEY_LENGTH = 253  # Kubernetes' limit for a Secret key
MAX_VALUE_BYTES = 64 * 1024
# Kubernetes refuses a Secret over 1 MiB; stay clear of it with a plain message.
MAX_TOTAL_BYTES = 768 * 1024


# Deleting the index would hide every credential and its bindings while the
# Secrets stay behind, so never suggest that.
_DAMAGED_INDEX = (
    f"The credential index (the {INDEX_CONFIGMAP} ConfigMap) is damaged. Repair its "
    "index.json or restore it from a backup. Do not delete it: the credentials "
    "and their app lists are recorded there."
)


class CredentialError(Exception):
    """A problem to show to the operator. The message never contains a value."""

    def __init__(self, message: str, status: int = 400, affected: list[str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        # Apps whose pods must still be restarted although the operation
        # failed part-way (for example the values changed but the index did not).
        self.affected = list(affected or [])


def _decoded_len(b64: str) -> int:
    """How many bytes a base64 string decodes to, without decoding it."""
    return len(b64) * 3 // 4 - b64.count("=", -2)


def _uid_of(secret: Any) -> str:
    """The cluster's own id for a Secret object ("" if it gave none)."""
    return str(getattr(getattr(secret, "metadata", None), "uid", None) or "")


def _new_id() -> str:
    """Tells one credential from a later one that reuses its name."""
    return _secrets.token_hex(8)


def slugify(display_name: str) -> str:
    """Turn a display name into a Secret name."""
    slug = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")
    return slug[:63].strip("-")


def is_legacy_marker(key: str) -> bool:
    return key.startswith((LEGACY_NAME_PREFIX, LEGACY_DESCRIPTION_PREFIX))


def key_problem(key: str) -> str | None:
    """Why *key* can't be used as a credential key, or None if it can."""
    if len(key) > MAX_KEY_LENGTH:
        return f"That key name is too long (the limit is {MAX_KEY_LENGTH} characters)."
    if not _KEY_RE.fullmatch(key):
        return (
            f"“{key}” is not a valid name. Use letters, numbers and "
            "underscores, and don't start with a number."
        )
    if is_legacy_marker(key):
        return f"“{key}” is not a valid name."
    upper = key.upper()
    if upper in _RESERVED_KEYS or upper.startswith(_RESERVED_PREFIXES):
        return f"“{key}” is reserved by the platform. Choose another name."
    return None


def injectable_keys(keys: list[str]) -> tuple[list[str], list[str]]:
    """Split a Secret's keys into those an app receives and those skipped.

    Legacy marker keys are dropped without comment; anything else that can't
    be an environment variable is returned as skipped.
    """
    usable, skipped = [], []
    for key in keys:
        if is_legacy_marker(key):
            continue
        (skipped if key_problem(key) else usable).append(key)
    return usable, skipped


def normalise_apps(apps: list[str]) -> list[str]:
    """Validate and de-duplicate ``team/app`` names."""
    seen: list[str] = []
    for raw in apps:
        app = raw.strip().strip("/")
        if not app:
            continue
        parts = app.split("/")
        if len(parts) != 2 or not all(_APP_PART_RE.fullmatch(p) for p in parts):
            raise CredentialError(
                f"“{app}” is not an app. Write it as team/app, for example marketing/calendar."
            )
        if app not in seen:
            seen.append(app)
    return sorted(seen)


def _b64url_decode(text: str) -> str:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode()


# One change to a credential at a time (the landing app is a single process).
# Without it two saves can interleave so that one's values end up under the
# other's app list, with both reporting success.
_name_locks: dict[str, threading.Lock] = {}
_name_locks_guard = threading.Lock()


def _name_lock(name: str) -> threading.Lock:
    with _name_locks_guard:
        if len(_name_locks) > 4096:
            for key in [k for k, lock in _name_locks.items() if not lock.locked()]:
                del _name_locks[key]
        return _name_locks.setdefault(name, threading.Lock())


class CredentialStore:
    """Create, change and look up credentials."""

    def __init__(self, core: Any = None, namespace: str | None = None) -> None:
        if core is None:
            try:
                config.load_incluster_config()
            except config.ConfigException:
                config.load_kube_config()
            core = client.CoreV1Api()
        self._core = core
        self._namespace = namespace or os.environ.get(
            "SUS_WORKLOADS_NAMESPACE", "sus-workloads"
        )

    # ------------------------------------------------------------------
    # Index (ConfigMap)
    # ------------------------------------------------------------------

    def _read_index(self) -> tuple[dict[str, dict], Any]:
        """Return ``(index, configmap)``; configmap is None if not created yet."""
        try:
            cm = self._core.read_namespaced_config_map(INDEX_CONFIGMAP, self._namespace)
        except ApiException as exc:
            if exc.status == 404:
                return {}, None
            raise
        try:
            index = json.loads((cm.data or {}).get(INDEX_KEY) or "{}")
        except ValueError:
            logger.error("Credential index %s is not valid JSON", INDEX_CONFIGMAP)
            raise CredentialError(_DAMAGED_INDEX, status=500)
        if not isinstance(index, dict) or not all(isinstance(v, dict) for v in index.values()):
            # Treating this as empty would let the next save overwrite it and
            # orphan every credential.
            logger.error("Credential index %s does not have the expected shape", INDEX_CONFIGMAP)
            raise CredentialError(_DAMAGED_INDEX, status=500)
        return index, cm

    def _change_index(self, change) -> dict[str, dict]:
        """Apply ``change(index)`` and save, retrying if someone else saved first."""
        for _ in range(4):
            index, cm = self._read_index()
            change(index)
            body = json.dumps(index, sort_keys=True, indent=1)
            try:
                if cm is None:
                    self._core.create_namespaced_config_map(
                        self._namespace,
                        client.V1ConfigMap(
                            metadata=client.V1ObjectMeta(
                                name=INDEX_CONFIGMAP, namespace=self._namespace
                            ),
                            data={INDEX_KEY: body},
                        ),
                    )
                else:
                    # Carries the resourceVersion it was read with, so a
                    # concurrent save makes this one fail with a conflict.
                    cm.data = {**(cm.data or {}), INDEX_KEY: body}
                    self._core.replace_namespaced_config_map(
                        INDEX_CONFIGMAP, self._namespace, cm
                    )
                return index
            except ApiException as exc:
                if exc.status != 409:
                    raise
        raise CredentialError("The credential index is busy. Try again.", status=503)

    # ------------------------------------------------------------------
    # Secrets
    # ------------------------------------------------------------------

    def _read_secret(self, name: str) -> Any | None:
        try:
            return self._core.read_namespaced_secret(name, self._namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    @staticmethod
    def _user_keys(secret: Any) -> list[str]:
        return sorted(k for k in (secret.data or {}) if not is_legacy_marker(k))

    def _check_name(self, name: str) -> None:
        from .routes.secrets import _is_protected  # avoids an import cycle

        if not _NAME_RE.fullmatch(name):
            raise CredentialError(
                "Give the credential a name with at least one letter or number."
            )
        if _is_protected(name) or name in (LEGACY_INDEX_SECRET, INDEX_CONFIGMAP):
            raise CredentialError("That name is reserved by the platform. Choose another.")

    @staticmethod
    def _check_values(values: dict[str, str]) -> None:
        for key, value in values.items():
            problem = key_problem(key)
            if problem:
                raise CredentialError(problem)
            if len(value.encode()) > MAX_VALUE_BYTES:
                raise CredentialError(f"The value for “{key}” is too large.")

    @staticmethod
    def _check_total(sizes: list[int]) -> None:
        if sum(sizes) > MAX_TOTAL_BYTES:
            raise CredentialError(
                "This credential is too large to store. Shorten its values or "
                "split it into two credentials."
            )

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list(self) -> list[dict]:
        """Every credential, with its key names. Never includes values."""
        self._import_legacy()
        index, _ = self._read_index()
        result = []
        for name, meta in index.items():
            secret = self._read_secret(name)
            result.append(self._describe(name, meta, secret))
        return sorted(result, key=lambda c: c["display_name"].lower())

    def get(self, name: str) -> dict | None:
        index, _ = self._read_index()
        if name not in index:
            return None
        return self._describe(name, index[name], self._read_secret(name))

    def _describe(self, name: str, meta: dict, secret: Any | None) -> dict:
        return {
            "name": name,
            "id": meta.get("id", ""),
            "display_name": meta.get("display_name") or name,
            "description": meta.get("description", ""),
            "apps": list(meta.get("apps") or []),
            "keys": self._user_keys(secret) if secret is not None else [],
            "missing": secret is None,
        }

    def for_app(self, team: str, app_slug: str) -> list[tuple[str, list[str]]]:
        """Credentials bound to ``team/app``: ``[(secret name, [key, ...])]``.

        Only keys that can be environment variables are returned; anything
        else is logged and left out.
        """
        app = f"{team}/{app_slug}"
        index, _ = self._read_index()
        bound = []
        from .routes.secrets import _is_protected  # avoids an import cycle

        for name in sorted(index):
            if app not in (index[name].get("apps") or []):
                continue
            if _is_protected(name):
                # The index is only written here, but never let it hand a
                # platform Secret to an app.
                logger.error("Ignoring index entry for platform Secret %s", name)
                continue
            secret = self._read_secret(name)
            if secret is None:
                logger.warning("Credential %s is bound to %s but its Secret is missing", name, app)
                continue
            usable, skipped = injectable_keys(sorted(secret.data or {}))
            if skipped:
                logger.warning(
                    "Credential %s: not passing %d key(s) to %s because they can't be "
                    "environment variables: %s", name, len(skipped), app, ", ".join(skipped),
                )
            if usable:
                bound.append((name, usable))
        return bound

    # ------------------------------------------------------------------
    # Changes
    # ------------------------------------------------------------------

    def create(
        self,
        display_name: str,
        description: str,
        values: dict[str, str],
        apps: list[str],
    ) -> str:
        """Create a credential and return its name."""
        display_name = display_name.strip()
        name = slugify(display_name)
        self._check_name(name)
        if not values:
            raise CredentialError("Add at least one key and value.")
        if len(values) > MAX_KEYS:
            raise CredentialError(f"A credential can hold at most {MAX_KEYS} keys.")
        self._check_values(values)
        self._check_total([len(k) + len(v.encode()) for k, v in values.items()])
        apps = normalise_apps(apps)

        index, _ = self._read_index()
        if name in index:
            raise CredentialError(f"A credential named “{name}” already exists.", status=409)
        try:
            created = self._core.create_namespaced_secret(
                self._namespace,
                client.V1Secret(
                    metadata=client.V1ObjectMeta(
                        name=name, namespace=self._namespace,
                        labels={CREDENTIAL_LABEL: "true"},
                    ),
                    string_data=dict(values),
                    type="Opaque",
                ),
            )
        except ApiException as exc:
            if exc.status == 409:
                raise CredentialError(
                    f"A Secret named “{name}” already exists in the cluster. "
                    "Choose another name.", status=409,
                )
            raise

        def add(idx: dict) -> None:
            idx[name] = {
                "id": _new_id(),
                "secret_uid": _uid_of(created),
                "display_name": display_name,
                "description": description.strip(),
                "apps": apps,
            }

        try:
            self._change_index(add)
        except Exception:
            # Without an index entry the page can't show or delete the Secret,
            # and the name could never be used again. Take it back out.
            try:
                # Only the Secret made above: something else may have taken
                # the name while it was unindexed.
                uid = _uid_of(created) or None
                self._core.delete_namespaced_secret(
                    name, self._namespace,
                    body=client.V1DeleteOptions(
                        preconditions=client.V1Preconditions(uid=uid)) if uid else None,
                )
            except Exception as cleanup:
                logger.error(
                    "Secret %s was created but could not be indexed or removed (%s); "
                    "delete it by hand", name, type(cleanup).__name__,
                )
            raise
        return name

    def update(self, name: str, *args, **kwargs) -> list[str]:
        """Change a credential (see ``_update``), one change to it at a time."""
        with _name_lock(name):
            return self._update(name, *args, **kwargs)

    def _update(
        self,
        name: str,
        display_name: str,
        description: str,
        set_values: dict[str, str],
        remove_keys: list[str],
        apps: list[str],
        expected_id: str | None = None,
    ) -> list[str]:
        """Change a credential. Keys not mentioned keep their stored value.

        *expected_id* is the id the form was opened with. If the credential
        has since been deleted and another made under the same name, the
        change is refused rather than applied to the newcomer.

        Returns the apps whose pods need restarting to see the change: every
        app bound before or after, if anything they receive changed.
        """
        index, _ = self._read_index()
        if name not in index:
            raise CredentialError("Credential not found.", status=404)
        self._check_same(index[name], expected_id)
        # The name may have been made a platform Secret since it was indexed.
        self._check_name(name)
        self._check_values(set_values)
        apps = normalise_apps(apps)
        seen_apps = list(index[name].get("apps") or [])

        values_changed = bool(set_values or remove_keys)
        if values_changed:
            secret = self._read_secret(name)
            if secret is None:
                raise CredentialError(
                    "This credential's Secret is missing from the cluster. "
                    "Delete the credential and add it again.", status=409,
                )
            # The Secret must be the one this index entry was made for, not a
            # later one under the same name. The replace below also carries
            # the version it was read at, so a swap after this check fails too.
            self._check_same_secret(index[name], secret)
            data = dict(secret.data or {})
            for key in remove_keys:
                data.pop(key, None)
            for key, value in set_values.items():
                data[key] = base64.b64encode(value.encode()).decode()
            user_keys = [k for k in data if not is_legacy_marker(k)]
            if not user_keys:
                raise CredentialError("A credential needs at least one key.")
            if len(user_keys) > MAX_KEYS:
                raise CredentialError(f"A credential can hold at most {MAX_KEYS} keys.")
            # Stored values are base64; three quarters of that is the real size.
            self._check_total([len(k) + _decoded_len(v) for k, v in data.items()])
            secret.data = data
            secret.string_data = None
            try:
                self._core.replace_namespaced_secret(name, self._namespace, secret)
            except ApiException as exc:
                if exc.status in (404, 409):
                    raise CredentialError(
                        "This credential changed while you were saving it. "
                        "Nothing was changed; open it again.", status=409,
                    ) from exc
                raise

        # The bindings this save actually replaces. Someone else may have
        # changed them since the form was opened, so they are taken from the
        # index as it is when the write goes through, not from the copy read
        # above.
        replaced: dict[str, list[str]] = {}

        def change(idx: dict) -> None:
            if name not in idx:
                # Deleted while this form was open: don't bring it back.
                raise CredentialError(
                    "This credential was deleted while you were editing it.", status=409,
                    affected=seen_apps if values_changed else [],
                )
            entry = idx[name]
            self._check_same(entry, expected_id, affected=seen_apps if values_changed else [])
            replaced["apps"] = list(entry.get("apps") or [])
            entry["display_name"] = display_name.strip() or name
            entry["description"] = description.strip()
            entry["apps"] = apps

        try:
            self._change_index(change)
        except Exception as exc:
            if not values_changed:
                raise
            # The values are already saved; every app using them needs a
            # restart even though the rest of the save failed.
            affected = self._bound_now(name, also=seen_apps)
            if isinstance(exc, CredentialError) and exc.status == 409:
                raise CredentialError(str(exc), status=409, affected=affected) from exc
            raise CredentialError(
                "The new values were saved, but the name, description and app list "
                "could not be. Open the credential and save those again.",
                status=getattr(exc, "status", None) or 502, affected=affected,
            ) from exc

        before = replaced.get("apps", seen_apps)
        if values_changed:
            return sorted(set(before) | set(apps))
        return sorted(set(before) ^ set(apps))

    def delete(self, name: str, expected_id: str | None = None) -> list[str]:
        """Delete a credential (see ``_delete``), one change to it at a time."""
        with _name_lock(name):
            return self._delete(name, expected_id)

    def _delete(self, name: str, expected_id: str | None = None) -> list[str]:
        """Delete a credential. Returns the apps that were using it.

        With *expected_id*, a delete that arrives after the credential was
        already deleted and another made under its name leaves the new one alone.
        """
        index, _ = self._read_index()
        if name not in index:
            raise CredentialError("Credential not found.", status=404)
        self._check_same(index[name], expected_id)
        self._check_name(name)
        seen_apps = list(index[name].get("apps") or [])
        uid = index[name].get("secret_uid") or None
        # The entry being deleted, whether or not the form named it: the
        # index removal below must not take out a newer one.
        deleting_id = index[name].get("id", "")
        try:
            # With the uid as a precondition the cluster refuses to delete a
            # different Secret that has taken this name since.
            self._core.delete_namespaced_secret(
                name, self._namespace,
                body=client.V1DeleteOptions(
                    preconditions=client.V1Preconditions(uid=uid)) if uid else None,
            )
        except ApiException as exc:
            if exc.status == 409:
                raise CredentialError(
                    "This credential was replaced by another with the same name. "
                    "Nothing was deleted.", status=409,
                ) from exc
            if exc.status != 404:
                raise
        removed: dict[str, list[str]] = {}

        def change(idx: dict) -> None:
            entry = idx.get(name)
            if entry is None:
                return
            if entry.get("id", "") != deleting_id:
                # Someone has already made a new credential with this name.
                return
            removed["apps"] = list(entry.get("apps") or [])
            del idx[name]

        try:
            self._change_index(change)
        except Exception as exc:
            # The values are gone, so the apps must restart either way.
            raise CredentialError(
                "The credential's values were deleted, but it could not be removed "
                "from the list. Delete it again to finish.",
                status=getattr(exc, "status", None) or 502,
                affected=self._bound_now(name, also=seen_apps),
            ) from exc
        return sorted(set(seen_apps) | set(removed.get("apps", [])))

    @staticmethod
    def _check_same_secret(entry: dict, secret: Any) -> None:
        recorded = entry.get("secret_uid") or ""
        if recorded and _uid_of(secret) and recorded != _uid_of(secret):
            raise CredentialError(
                "This credential was deleted and replaced by another with the same "
                "name. Nothing was changed; open it again.", status=409,
            )

    @staticmethod
    def _check_same(entry: dict, expected_id: str | None, affected: list[str] | None = None) -> None:
        if expected_id is not None and entry.get("id", "") != expected_id:
            raise CredentialError(
                "This credential was deleted and replaced by another with the same "
                "name while you had it open. Nothing was changed.",
                status=409, affected=affected,
            )

    def _bound_now(self, name: str, also: list[str]) -> list[str]:
        """Apps bound to *name* as the index stands now, plus *also*.

        Used after a partial failure: someone may have bound another app
        since this operation first read the index.
        """
        apps = set(also)
        try:
            index, _ = self._read_index()
            apps.update((index.get(name) or {}).get("apps") or [])
        except Exception:
            pass
        return sorted(apps)

    def is_managed(self, name: str) -> bool:
        """True if *name* is a credential in the index."""
        index, _ = self._read_index()
        return name in index

    # ------------------------------------------------------------------
    # Credentials made by the old Credential Manager app
    # ------------------------------------------------------------------

    def _import_legacy(self) -> None:
        """Add credentials the starter-pack app created to the index, unbound."""
        try:
            legacy = self._read_secret(LEGACY_INDEX_SECRET)
            if legacy is None:
                return
            index, _ = self._read_index()
            names = [
                n for n in (legacy.data or {})
                if n != "__v1__" and n not in index and _NAME_RE.fullmatch(n)
            ]
            found: dict[str, dict] = {}
            for name in names:
                try:
                    self._check_name(name)
                except CredentialError:
                    continue
                secret = self._read_secret(name)
                if secret is None:
                    continue
                display, description = name, ""
                for key in secret.data or {}:
                    try:
                        if key.startswith(LEGACY_NAME_PREFIX):
                            display = _b64url_decode(key[len(LEGACY_NAME_PREFIX):])
                        elif key.startswith(LEGACY_DESCRIPTION_PREFIX):
                            description = _b64url_decode(key[len(LEGACY_DESCRIPTION_PREFIX):])
                    except Exception:
                        pass
                found[name] = {"id": _new_id(), "secret_uid": _uid_of(secret),
                               "display_name": display,
                               "description": description, "apps": []}
            if found:
                self._change_index(
                    lambda idx: [idx.setdefault(n, m) for n, m in found.items()]
                )
                logger.info("Imported %d credential(s) from the old Credential Manager", len(found))
        except CredentialError:
            raise
        except Exception:
            # The old index is a convenience; never let it break the page.
            logger.warning("Could not import credentials from %s", LEGACY_INDEX_SECRET, exc_info=True)


def env_for_app(team: str, app_slug: str, core: Any = None, namespace: str | None = None,
                strict: bool = False) -> list:
    """Environment entries that give ``team/app`` the credentials bound to it.

    One ``secretKeyRef`` entry per key, so the kubelet reads the value and the
    landing app never does. ``SUS_CREDENTIAL_KEYS`` lists the names (not the
    values) so the assistant in a build pod can see what is available.

    Normally never raises: an app must still start if credentials can't be
    looked up. With *strict* (a restart made because credentials changed) a
    failed lookup is raised instead, so a working pod is not swapped for one
    with nothing.
    """
    try:
        bound = CredentialStore(core=core, namespace=namespace).for_app(team, app_slug)
    except Exception:
        if strict:
            raise
        logger.warning(
            "Could not look up credentials for %s/%s; starting it without any",
            team, app_slug, exc_info=True,
        )
        return []
    env: list = []
    seen: dict[str, str] = {}
    for secret_name, keys in bound:
        for key in keys:
            if key in seen:
                logger.warning(
                    "%s/%s: key %s is in both %s and %s; using the one from %s",
                    team, app_slug, key, seen[key], secret_name, seen[key],
                )
                continue
            seen[key] = secret_name
            env.append(client.V1EnvVar(
                name=key,
                value_from=client.V1EnvVarSource(
                    secret_key_ref=client.V1SecretKeySelector(
                        name=secret_name, key=key, optional=True,
                    ),
                ),
            ))
    if env:
        env.append(client.V1EnvVar(name="SUS_CREDENTIAL_KEYS", value=",".join(sorted(seen))))
    return env
