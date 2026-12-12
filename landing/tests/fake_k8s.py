"""A dict-backed stand-in for the parts of CoreV1Api the credential code uses."""

import base64
import copy
from types import SimpleNamespace

from kubernetes.client.rest import ApiException


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


class FakeCore:
    def __init__(self):
        self.secrets = {}      # name -> {"data": {key: b64}, "labels": {}}
        self.configmaps = {}   # name -> {"data": {...}, "version": int}
        self.calls = []
        self.conflicts = 0     # fail this many config map writes with 409
        self.fail_secret_write = None

    # -- helpers for tests ------------------------------------------------
    def add_secret(self, name, **values):
        self.secrets[name] = {"data": {k: _b64(v) for k, v in values.items()},
                              "labels": {}, "uid": self._next_uid()}

    def _next_uid(self):
        self._uids = getattr(self, "_uids", 0) + 1
        return f"uid-{self._uids}"

    def value(self, name, key):
        return base64.b64decode(self.secrets[name]["data"][key]).decode()

    # -- secrets ------------------------------------------------------------
    def read_namespaced_secret(self, name, namespace):
        self.calls.append(("read_secret", name))
        if name not in self.secrets:
            raise ApiException(status=404)
        stored = self.secrets[name]
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, creation_timestamp=None,
                                     labels=dict(stored["labels"]), uid=stored["uid"]),
            data=dict(stored["data"]), string_data=None,
        )

    def create_namespaced_secret(self, namespace, body):
        self.calls.append(("create_secret", body.metadata.name))
        if self.fail_secret_write:
            raise self.fail_secret_write
        if body.metadata.name in self.secrets:
            raise ApiException(status=409)
        self.secrets[body.metadata.name] = {
            "data": {k: _b64(v) for k, v in (body.string_data or {}).items()},
            "labels": dict(body.metadata.labels or {}),
            "uid": self._next_uid(),
        }
        return self.read_namespaced_secret(body.metadata.name, namespace)

    def replace_namespaced_secret(self, name, namespace, body):
        self.calls.append(("replace_secret", name))
        if self.fail_secret_write:
            raise self.fail_secret_write
        if name not in self.secrets:
            raise ApiException(status=404)
        if getattr(body.metadata, "uid", None) not in (None, self.secrets[name]["uid"]):
            raise ApiException(status=409)   # as the real API does for a stale object
        data = dict(body.data or {})
        data.update({k: _b64(v) for k, v in (body.string_data or {}).items()})
        self.secrets[name]["data"] = data

    def delete_namespaced_secret(self, name, namespace, body=None):
        self.calls.append(("delete_secret", name))
        if name not in self.secrets:
            raise ApiException(status=404)
        wanted = getattr(getattr(body, "preconditions", None), "uid", None)
        if wanted and wanted != self.secrets[name]["uid"]:
            raise ApiException(status=409)
        del self.secrets[name]

    def list_namespaced_secret(self, *_args, **_kwargs):
        raise AssertionError("the platform must not list Secrets")

    # -- config maps --------------------------------------------------------
    def read_namespaced_config_map(self, name, namespace):
        if name not in self.configmaps:
            raise ApiException(status=404)
        stored = self.configmaps[name]
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, resource_version=str(stored["version"])),
            data=copy.deepcopy(stored["data"]),
        )

    def create_namespaced_config_map(self, namespace, body):
        if body.metadata.name in self.configmaps:
            raise ApiException(status=409)
        self.configmaps[body.metadata.name] = {"data": dict(body.data), "version": 1}

    def replace_namespaced_config_map(self, name, namespace, body):
        stored = self.configmaps[name]
        if self.conflicts:
            self.conflicts -= 1
            stored["version"] += 1
            raise ApiException(status=409)
        if body.metadata.resource_version != str(stored["version"]):
            raise ApiException(status=409)
        stored["data"] = dict(body.data)
        stored["version"] += 1
