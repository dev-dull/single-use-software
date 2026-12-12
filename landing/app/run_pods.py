"""Run pod lifecycle manager — create, monitor, and tear down run pods."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from datetime import datetime, timezone

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from .credentials import env_for_app

logger = logging.getLogger(__name__)

# A pod in one of these phases never runs again.
_TERMINAL_PHASES = ("Succeeded", "Failed")

# How long a pod that is being deleted is taken as a sign that its successor is
# on the way. A pod on an unreachable node can stay "terminating" for ever, so
# past this it no longer holds up a replacement.
_DELETING_WAIT_SECONDS = 90.0

# When a run pod was last created for an app, by anyone in this process
# (publish, rollback or the run route). A new pod takes a moment to show up in
# a lookup, so the run route checks this before auto-creating another.
RECENT_CREATE_SECONDS = 30.0
_recent_creates: dict[tuple[str, str], float] = {}


def mark_created(team: str, app_slug: str) -> tuple[float, float | None]:
    """Record that a run pod for this app is being created now.

    Returns a reservation to hand to ``unmark_created`` if the create fails.
    """
    key = (team, app_slug)
    previous = _recent_creates.get(key)
    stamp = time.monotonic()
    if previous is not None and stamp <= previous:
        stamp = previous + 1e-6  # keep reservations distinguishable
    _recent_creates[key] = stamp
    return stamp, previous


def unmark_created(team: str, app_slug: str, reservation: tuple[float, float | None]) -> None:
    """Withdraw a reservation after a failed create.

    Only this attempt's mark is undone: if another create for the same app
    has marked it since, that one's protection stays in place.
    """
    key = (team, app_slug)
    stamp, previous = reservation
    if _recent_creates.get(key) != stamp:
        return
    if previous is None:
        del _recent_creates[key]
    else:
        _recent_creates[key] = previous


def recently_created(team: str, app_slug: str) -> bool:
    """True if a run pod for this app was created moments ago."""
    last = _recent_creates.get((team, app_slug))
    return last is not None and time.monotonic() - last < RECENT_CREATE_SECONDS


class RunPodManager:
    """Wraps the Kubernetes Python client to manage run pods.

    Run pods serve published applications in read-only mode — no Claude
    session, no editing.  They are lighter-weight than build pods.
    """

    def __init__(self) -> None:
        # Load cluster config (in-cluster first, fallback to kubeconfig for local dev)
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()

        self._core = client.CoreV1Api()
        self._namespace = os.environ.get("SUS_WORKLOADS_NAMESPACE", "sus-workloads")

        # Resource defaults — lighter than build pods
        self._cpu_request = os.environ.get("SUS_RUN_CPU_REQUEST", "100m")
        self._cpu_limit = os.environ.get("SUS_RUN_CPU_LIMIT", "500m")
        self._mem_request = os.environ.get("SUS_RUN_MEM_REQUEST", "128Mi")
        self._mem_limit = os.environ.get("SUS_RUN_MEM_LIMIT", "256Mi")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _short_hash(team: str, app_slug: str) -> str:
        """Return an 8-char hex hash for pod-name uniqueness."""
        digest = hashlib.sha256(
            f"{team}:{app_slug}:{datetime.now(timezone.utc).isoformat()}".encode()
        )
        return digest.hexdigest()[:8]

    def _pod_manifest(
        self,
        name: str,
        team: str,
        app_slug: str,
        image: str,
        strict_credentials: bool = False,
        commit: str | None = None,
    ) -> client.V1Pod:
        # Get the repo URL from ConfigMap or env var.
        repo_url = ""
        try:
            from .repo_config import RepoConfigManager
            repo_url = RepoConfigManager().get_url()
        except Exception:
            pass
        if not repo_url:
            repo_url = os.environ.get("SUS_GIT_REPO_URL", "")

        return client.V1Pod(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self._namespace,
                labels={
                    "app.kubernetes.io/component": "run",
                    "sus.dev/team": team,
                    "sus.dev/app": app_slug,
                    # Which commit this pod serves, so a replacement can be
                    # compared with the app's active version (#152).
                    **({"sus.dev/commit": commit} if commit else {}),
                },
            ),
            spec=client.V1PodSpec(
                restart_policy="Always",
                containers=[
                    client.V1Container(
                        name="app",
                        image=image,
                        image_pull_policy="IfNotPresent",
                        command=["/run-entrypoint.sh"],
                        ports=[
                            client.V1ContainerPort(container_port=3000, name="http"),
                        ],
                        env=[
                            client.V1EnvVar(name="APP_TEAM", value=team),
                            client.V1EnvVar(name="APP_SLUG", value=app_slug),
                            client.V1EnvVar(name="GIT_REPO_URL", value=repo_url),
                            # #152: the pod serves the app's active version, not
                            # whatever the repo's default branch holds now.
                            *(
                                [client.V1EnvVar(name="GIT_COMMIT", value=commit)]
                                if commit
                                else []
                            ),
                            client.V1EnvVar(
                                name="GIT_TOKEN",
                                value_from=client.V1EnvVarSource(
                                    secret_key_ref=client.V1SecretKeySelector(
                                        name="sus-git-token",
                                        key="GIT_TOKEN",
                                        optional=True,
                                    ),
                                ),
                            ),
                        ]
                        # Credentials an operator has allowed this app to use.
                        + env_for_app(team, app_slug, core=self._core, namespace=self._namespace,
                                      strict=strict_credentials),
                        resources=client.V1ResourceRequirements(
                            requests={
                                "cpu": self._cpu_request,
                                "memory": self._mem_request,
                            },
                            limits={
                                "cpu": self._cpu_limit,
                                "memory": self._mem_limit,
                            },
                        ),
                    )
                ],
            ),
        )

    @staticmethod
    def _pod_to_dict(pod: client.V1Pod) -> dict:
        """Extract useful status info from a V1Pod object."""
        return {
            "name": pod.metadata.name,
            "phase": pod.status.phase if pod.status else None,
            "pod_ip": pod.status.pod_ip if pod.status else None,
            "ports": {"http": 3000},
            "labels": pod.metadata.labels or {},
            "image": RunPodManager._image_of(pod),
        }

    @staticmethod
    def _image_of(pod: client.V1Pod) -> str | None:
        containers = getattr(getattr(pod, "spec", None), "containers", None) or []
        return containers[0].image if containers else None

    @staticmethod
    def _why_finished(pod: client.V1Pod) -> str:
        """A short description of why a pod stopped, for the log."""
        status = pod.status
        parts = []
        if getattr(status, "reason", None):
            parts.append(f"reason {status.reason}")
        for cs in getattr(status, "container_statuses", None) or []:
            term = getattr(getattr(cs, "state", None), "terminated", None)
            if term:
                parts.append(
                    f"container {cs.name}: {term.reason}, exit code {term.exit_code}"
                )
        return "; ".join(parts) or "no detail recorded"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_run_pod(self, team: str, app_slug: str, image: str,
                       strict_credentials: bool = False,
                       commit: str | None = None) -> dict:
        """Create a run pod and return its status info.

        With *strict_credentials* the create fails if the app's credentials
        can't be looked up, instead of starting the pod without them. *commit*
        is the app version the pod must serve (#152); without it the pod falls
        back to the repository's default branch.
        """
        short = self._short_hash(team, app_slug)
        name = f"run-{team}-{app_slug}-{short}"
        # Reserved before the manifest is built: building it reads the app's
        # credential bindings, and a credential change that lands in between
        # must be able to see that a pod is on its way.
        reservation = mark_created(team, app_slug)
        try:
            manifest = self._pod_manifest(
                name, team, app_slug, image,
                strict_credentials=strict_credentials, commit=commit,
            )
            pod = self._core.create_namespaced_pod(
                namespace=self._namespace, body=manifest
            )
        except Exception:
            unmark_created(team, app_slug, reservation)
            raise
        return self._pod_to_dict(pod)

    def get_run_pod(self, pod_name: str) -> dict | None:
        """Return pod status info or None if not found."""
        try:
            pod = self._core.read_namespaced_pod(
                name=pod_name, namespace=self._namespace
            )
            return self._pod_to_dict(pod)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def find_run_pods(self, team: str, app_slug: str, timeout: float | None = None) -> list[dict]:
        """Every run pod of this app that is not finished or being deleted.

        There should be one, but overlapping operations can leave more.
        *timeout* bounds the lookup, in seconds.
        """
        extra = {"_request_timeout": max(timeout, 0.5)} if timeout is not None else {}
        pods = self._core.list_namespaced_pod(
            namespace=self._namespace,
            label_selector=(
                f"app.kubernetes.io/component=run,"
                f"sus.dev/team={team},"
                f"sus.dev/app={app_slug}"
            ),
            **extra,
        )
        return [
            self._pod_to_dict(pod) for pod in pods.items
            if not pod.metadata.deletion_timestamp
            and (pod.status.phase if pod.status else None) not in _TERMINAL_PHASES
        ]

    def find_run_pod(
        self, team: str, app_slug: str, *, include_deleting: bool = False
    ) -> dict | None:
        """Find the usable run pod for this app by label selector.

        A pod that has finished (``Succeeded`` / ``Failed``, e.g. after a
        node shutdown) never runs again, and nothing replaces a bare pod.
        Such pods are deleted here and reported as absent, so the caller
        creates a fresh one instead of waiting on it forever (#146).

        A pod already being deleted can't serve, so it is skipped. With
        *include_deleting* it is still returned (without an IP) when nothing
        else matches and its deletion began recently: a caller deciding
        whether to create a pod should give a publish or rollback that is
        replacing it the chance to create the successor. A pod that has been
        terminating for longer is ignored, so one stuck on a dead node can't
        block a replacement.

        If several pods match, one that is running and has an IP wins.
        """
        label_selector = (
            f"app.kubernetes.io/component=run,"
            f"sus.dev/team={team},"
            f"sus.dev/app={app_slug}"
        )
        pods = self._core.list_namespaced_pod(
            namespace=self._namespace,
            label_selector=label_selector,
        )
        usable = []
        deleting = []
        for pod in pods.items:
            deleted_at = pod.metadata.deletion_timestamp
            if deleted_at:
                age = (datetime.now(timezone.utc) - deleted_at).total_seconds()
                if age < _DELETING_WAIT_SECONDS:
                    deleting.append(
                        {**self._pod_to_dict(pod), "pod_ip": None, "deleting": True}
                    )
                continue
            phase = pod.status.phase if pod.status else None
            if phase in _TERMINAL_PHASES:
                # The pod's own record of why it stopped goes with it, so
                # keep that in the log.
                logger.warning(
                    "Deleting finished run pod %s (phase %s, %s)",
                    pod.metadata.name, phase, self._why_finished(pod),
                )
                try:
                    self.delete_run_pod(pod.metadata.name)
                except Exception:
                    logger.warning(
                        "Could not delete finished run pod %s", pod.metadata.name,
                        exc_info=True,
                    )
                continue
            usable.append(self._pod_to_dict(pod))
        if not usable:
            return deleting[0] if include_deleting and deleting else None
        for info in usable:
            if info["phase"] == "Running" and info["pod_ip"]:
                return info
        return usable[0]

    def delete_run_pod(self, pod_name: str) -> None:
        """Delete a run pod by name."""
        try:
            self._core.delete_namespaced_pod(
                name=pod_name,
                namespace=self._namespace,
                body=client.V1DeleteOptions(grace_period_seconds=5),
            )
        except ApiException as exc:
            if exc.status != 404:
                raise

    def list_run_pods(self) -> list[dict]:
        """List all run pods."""
        label_selector = "app.kubernetes.io/component=run"
        pods = self._core.list_namespaced_pod(
            namespace=self._namespace,
            label_selector=label_selector,
        )
        return [self._pod_to_dict(p) for p in pods.items]
