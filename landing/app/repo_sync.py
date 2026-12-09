"""Sync the app repo to a local clone for catalog and run-mode serving."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

CLONE_DIR = Path(os.environ.get("SUS_REPO_CLONE_DIR", "/data/repo"))
APPS_DIR = CLONE_DIR

DEFAULT_SYNC_INTERVAL_SECONDS = 60
GIT_TIMEOUT_SECONDS = 60


def _sync_interval() -> int:
    """Seconds between background syncs (``SUS_REPO_SYNC_INTERVAL``)."""
    raw = os.environ.get("SUS_REPO_SYNC_INTERVAL", "")
    try:
        interval = int(raw)
    except ValueError:
        interval = 0
    if interval <= 0:
        if raw:
            logger.warning("Ignoring invalid SUS_REPO_SYNC_INTERVAL=%r", raw)
        return DEFAULT_SYNC_INTERVAL_SECONDS
    return interval


def _get_repo_url() -> str:
    """Get the app repo URL, injecting the git token for HTTPS auth if available."""
    # Check ConfigMap first, then env var.
    url = ""
    try:
        from .repo_config import RepoConfigManager
        url = RepoConfigManager().get_url()
    except Exception:
        pass
    if not url:
        url = os.environ.get("SUS_GIT_REPO_URL", "")
    if not url:
        return ""

    # Try to get the git token from the K8s secret.
    token = None
    try:
        from .git_token import GitTokenManager
        mgr = GitTokenManager()
        token = mgr.get_token()
    except Exception:
        pass

    # Inject token as user:password credentials. The username-only form
    # (https://TOKEN@host) cannot authenticate non-interactively: git treats
    # the token as a username and prompts for a password, which fails in a
    # pod. "x-access-token" is GitHub's documented username for token auth
    # and is accepted by GitLab/Gitea as well.
    if token:
        if url.startswith("https://"):
            url = re.sub(r"^https://", f"https://x-access-token:{token}@", url)
        elif url.startswith("http://"):
            url = re.sub(r"^http://", f"http://x-access-token:{token}@", url)

    return url


def _run(cmd: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess:
    """Run *cmd*, killing its whole process group if it times out.

    ``subprocess.run(timeout=...)`` kills only the direct child, so a git
    helper stuck on the network (``git-remote-https``) would outlive it and
    pile up while the remote is unreachable (#126).
    """
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # start_new_session made the child a group leader, so pgid == pid.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _run_git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return _run(["git"] + list(args), cwd or CLONE_DIR, GIT_TIMEOUT_SECONDS)


# The background loop syncs in a worker thread, so it can overlap with the
# direct callers (publish, setup). Two gits in one clone fight over index.lock.
_sync_lock = threading.Lock()


def clone_or_pull() -> bool:
    """Clone the app repo (first time) or pull latest changes."""
    with _sync_lock:
        return _clone_or_pull()


def _clone_or_pull() -> bool:
    url = _get_repo_url()
    if not url:
        logger.warning("SUS_GIT_REPO_URL not set — catalog will be empty")
        return False

    if (CLONE_DIR / ".git").is_dir():
        # Update the remote URL in case the token changed.
        _run_git("remote", "set-url", "origin", url)
        result = _run_git("pull", "--ff-only")
        if result.returncode == 0:
            logger.info("Pulled latest from app repo")
            return True
        else:
            logger.warning("Git pull failed: %s", result.stderr.strip())
            _run_git("fetch", "origin")
            _run_git("reset", "--hard", "origin/main")
            return True
    else:
        CLONE_DIR.mkdir(parents=True, exist_ok=True)
        result = _run_git("clone", url, str(CLONE_DIR))
        if result.returncode == 0:
            logger.info("Cloned app repo to %s", CLONE_DIR)
            return True
        else:
            logger.error("Git clone failed: %s", result.stderr.strip())
            return False


async def sync_now() -> None:
    """Sync immediately without blocking the event loop; never raises.

    For request handlers that want the catalog refreshed before they respond.
    A sync may have to wait for the background one to release the lock, so
    calling ``clone_or_pull()`` directly from a handler would stall the loop.
    """
    try:
        await asyncio.to_thread(clone_or_pull)
    except Exception as exc:
        # Type only: the exception text can carry the token-bearing remote URL.
        logger.warning("Repo sync failed: %s", type(exc).__name__)


def get_apps_root() -> Path:
    """Return the path to the app directories in the local clone."""
    return APPS_DIR


async def start_sync_loop(interval_seconds: int | None = None) -> None:
    """Periodically pull the app repo to pick up published apps."""
    if interval_seconds is None:
        interval_seconds = _sync_interval()
    while True:
        try:
            # In a thread: git can block for minutes and must not stall requests.
            await asyncio.to_thread(clone_or_pull)
        except Exception:
            logger.exception("Repo sync failed")
        await asyncio.sleep(interval_seconds)
