"""Restart run pods so an app picks up a credential change."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def restart_run_pods(apps: list[str]) -> list[str]:
    """Delete the run pod of each ``team/app``; the run route starts a new one
    on the next request. Returns the apps whose pod could not be deleted.

    Build sessions are left alone: restarting one would end someone's work.
    They get the change the next time they start.
    """
    from .run_pods import RunPodManager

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
            if pod:
                mgr.delete_run_pod(pod["name"])
                logger.info("Restarted %s after a credential change", app)
        except Exception:
            logger.warning("Could not restart %s after a credential change", app, exc_info=True)
            failed.append(app)
    return failed
