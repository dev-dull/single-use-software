"""Restart run pods so an app picks up a credential change."""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

# How long to wait for a run pod that is being created right now to show up,
# so it can be replaced: it may have been built with the old bindings.
_IN_FLIGHT_WAIT_SECONDS = 5.0

# One restart per app at a time. Two overlapping saves would otherwise each
# delete the same pod and each start a replacement.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(app: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(app, threading.Lock())


# Apps whose restart failed and has not succeeded since. Kept in memory: it is
# lost if the landing app restarts, and the page says so.
_pending: set[str] = set()
_pending_guard = threading.Lock()


def pending_restarts() -> list[str]:
    """Apps that still need a restart to pick up a credential change."""
    with _pending_guard:
        return sorted(_pending)


def restart_run_pods(apps: list[str]) -> list[str]:
    """Replace the run pods of each ``team/app``. Returns the apps that could
    not be restarted.

    Every run pod the app has is replaced, not just the first one found: a
    stray extra pod would keep serving with the old environment.

    The replacement is created here, with the image the old pod was running,
    rather than left to the run route: that route always uses the default
    image, which would silently undo a rollback to an earlier version.

    Build sessions are left alone: restarting one would end someone's work.
    They get the change the next time they start.
    """
    from .run_pods import RunPodManager

    try:
        mgr = RunPodManager()
    except Exception:
        logger.warning("Could not reach the cluster to restart apps", exc_info=True)
        with _pending_guard:
            _pending.update(apps)
        return list(apps)

    failed: list[str] = []
    for app in apps:
        team, _, app_slug = app.partition("/")
        with _lock_for(app):
            try:
                if not _restart_one(mgr, team, app_slug):
                    failed.append(app)
            except Exception:
                logger.warning("Could not restart %s after a credential change", app, exc_info=True)
                failed.append(app)
            finally:
                _forget_address(team, app_slug)
    with _pending_guard:
        _pending.difference_update(a for a in apps if a not in failed)
        _pending.update(failed)
    return failed


def _restart_one(mgr, team: str, app_slug: str) -> bool:
    from .run_pods import recently_created

    app = f"{team}/{app_slug}"
    pods = mgr.find_run_pods(team, app_slug)
    if not pods and recently_created(team, app_slug):
        # A pod is on its way and may carry the old bindings.
        deadline = time.monotonic() + _IN_FLIGHT_WAIT_SECONDS
        while not pods and time.monotonic() < deadline:
            time.sleep(0.5)
            # Bounded by what is left of the wait, so a slow cluster cannot
            # hold this app's lock (and the operator's save) much longer.
            pods = mgr.find_run_pods(
                team, app_slug, timeout=max(deadline - time.monotonic(), 0.5)
            )
        if not pods:
            logger.warning("%s is starting but its pod did not appear; not restarted", app)
            return False
    if not pods:
        return True  # nothing running; it starts with the new values on demand

    # Make sure the replacement can be given its credentials before taking
    # the old pods away. Pod creation itself carries on without credentials
    # when they can't be looked up, which is right for a first start but would
    # here swap a working app for one with nothing, and call it a success.
    from .credentials import CredentialStore

    try:
        CredentialStore(core=mgr._core, namespace=mgr._namespace).for_app(team, app_slug)
    except Exception:
        logger.warning("Could not look up credentials for %s; leaving it running as it is", app, exc_info=True)
        return False

    image = next((p.get("image") for p in pods if p.get("image")), None)
    for pod in pods:
        mgr.delete_run_pod(pod["name"])
    if not image:
        return True  # the run route starts one on the next request
    try:
        mgr.create_run_pod(team=team, app_slug=app_slug, image=image, strict_credentials=True)
    except Exception:
        # The old pods are gone and the run route will start one on the next
        # request, but with the default image: say so rather than report success.
        logger.warning(
            "Deleted the run pod of %s but could not start its replacement (image %s)",
            app, image, exc_info=True,
        )
        return False
    logger.info("Restarted %s after a credential change", app)
    return True


def _forget_address(team: str, app_slug: str) -> None:
    """Drop the run route's remembered pod address for this app."""
    try:
        from .routes.run import forget_run_pod

        forget_run_pod(team, app_slug)
    except Exception:
        pass
