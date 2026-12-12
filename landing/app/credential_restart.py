"""Restart run pods so an app picks up a credential change."""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

# How long to wait for a run pod that is being created right now to show up,
# so it can be replaced: it may have been built with the old bindings.
_IN_FLIGHT_WAIT_SECONDS = 5.0


def restart_run_pods(apps: list[str]) -> list[str]:
    """Replace the run pod of each ``team/app``. Returns the apps that could
    not be restarted.

    The replacement is created here, with the image the old pod was running,
    rather than left to the run route: that route always uses the default
    image, which would silently undo a rollback to an earlier version.

    Build sessions are left alone: restarting one would end someone's work.
    They get the change the next time they start.
    """
    from .run_pods import RunPodManager, recently_created

    failed: list[str] = []
    try:
        mgr = RunPodManager()
    except Exception:
        logger.warning("Could not reach the cluster to restart apps", exc_info=True)
        return list(apps)

    for app in apps:
        team, _, app_slug = app.partition("/")
        try:
            pod = mgr.find_run_pod(team, app_slug)
            if pod is None and recently_created(team, app_slug):
                # A pod is on its way and may carry the old bindings.
                deadline = time.monotonic() + _IN_FLIGHT_WAIT_SECONDS
                while pod is None and time.monotonic() < deadline:
                    time.sleep(0.5)
                    pod = mgr.find_run_pod(team, app_slug)
                if pod is None:
                    logger.warning("%s is starting but its pod did not appear; not restarted", app)
                    failed.append(app)
                    continue
            if pod:
                mgr.delete_run_pod(pod["name"])
                if pod.get("image"):
                    try:
                        mgr.create_run_pod(team=team, app_slug=app_slug, image=pod["image"])
                    except Exception:
                        # The run route starts one on the next request.
                        logger.warning(
                            "Deleted the run pod of %s but could not start its replacement",
                            app, exc_info=True,
                        )
                logger.info("Restarted %s after a credential change", app)
        except Exception:
            logger.warning("Could not restart %s after a credential change", app, exc_info=True)
            failed.append(app)
        finally:
            _forget_address(team, app_slug)
    return failed


def _forget_address(team: str, app_slug: str) -> None:
    """Drop the run route's remembered pod address for this app."""
    try:
        from .routes import run as run_routes

        run_routes._run_pod_ips.pop((team, app_slug), None)
    except Exception:
        pass
