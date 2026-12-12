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


# Apps whose restart failed and has not succeeded since, with the image their
# replacement should run (None if unknown). Kept in memory: it is lost if the
# landing app restarts, and the page says so.
_pending: dict[str, str | None] = {}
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
            for app in apps:
                _pending.setdefault(app, None)
        return list(apps)

    failed: list[str] = []
    for app in apps:
        team, _, app_slug = app.partition("/")
        with _lock_for(app):
            with _pending_guard:
                owed_image = _pending.get(app)
            ok, image = False, owed_image
            try:
                ok, image = _restart_one(mgr, team, app_slug, owed_image)
            except Exception:
                logger.warning("Could not restart %s after a credential change", app, exc_info=True)
            finally:
                _forget_address(team, app_slug)
                # Recorded while still holding this app's lock, so results
                # are recorded in the order the restarts happened.
                with _pending_guard:
                    if ok:
                        _pending.pop(app, None)
                    else:
                        _pending[app] = image or _pending.get(app)
            if not ok:
                failed.append(app)
    return failed


def _restart_one(mgr, team: str, app_slug: str, owed_image: str | None = None) -> tuple[bool, str | None]:
    """Restart one app. Returns ``(succeeded, image)``; on failure *image* is
    what the replacement should run when the restart is tried again.

    *owed_image* is the image of a replacement that an earlier attempt
    deleted the pod for but could not create.
    """
    from .run_pods import recently_created

    app = f"{team}/{app_slug}"
    # One budget for finding the pods. Each lookup's timeout bounds a silent
    # connection, not a slow trickle of data, so the total can run a little over.
    deadline = time.monotonic() + _IN_FLIGHT_WAIT_SECONDS
    pods = mgr.find_run_pods(team, app_slug, timeout=_IN_FLIGHT_WAIT_SECONDS)
    if not pods and recently_created(team, app_slug):
        # A pod is on its way and may carry the old bindings.
        while not pods and time.monotonic() < deadline:
            time.sleep(0.5)
            pods = mgr.find_run_pods(
                team, app_slug, timeout=max(deadline - time.monotonic(), 0.5)
            )
        if not pods:
            logger.warning("%s is starting but its pod did not appear; not restarted", app)
            return False, owed_image
    if not pods and not owed_image:
        return True, None  # nothing running; it starts with the new values on demand

    # Make sure the replacement can be given its credentials before taking
    # the old pods away.
    from .credentials import CredentialStore

    try:
        CredentialStore(core=mgr._core, namespace=mgr._namespace).for_app(team, app_slug)
    except Exception:
        logger.warning("Could not look up credentials for %s; leaving it as it is", app, exc_info=True)
        return False, owed_image

    image = next((p.get("image") for p in pods if p.get("image")), None) or owed_image
    try:
        for pod in pods:
            mgr.delete_run_pod(pod["name"])
    except Exception:
        # A delete can take effect even though its answer was an error, and
        # some pods may already be gone. Keep the image so a retry starts the
        # right version instead of finding nothing and calling it done.
        logger.warning("Could not delete every run pod of %s", app, exc_info=True)
        return False, image
    if not image:
        return True, None  # the run route starts one on the next request
    try:
        # Strict: if the credentials can't be read at this moment the create
        # fails, rather than starting the app with none and calling it done.
        mgr.create_run_pod(team=team, app_slug=app_slug, image=image, strict_credentials=True)
    except Exception:
        logger.warning(
            "Deleted the run pod of %s but could not start its replacement (image %s)",
            app, image, exc_info=True,
        )
        return False, image
    logger.info("Restarted %s after a credential change", app)
    return True, image


def _forget_address(team: str, app_slug: str) -> None:
    """Drop the run route's remembered pod address for this app."""
    try:
        from .routes.run import forget_run_pod

        forget_run_pod(team, app_slug)
    except Exception:
        pass
