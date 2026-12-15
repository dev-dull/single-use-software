"""Run-mode routes — serve published apps via proxied run pods."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from ..deps import resolve_identity
from ..identity import UserIdentity
from ..proxy import http_proxy
from ..published_apps import PublishedAppStore
from ..run_pods import RunPodManager, mark_created, recently_created, unmark_created
from ..versions import VersionTracker

logger = logging.getLogger(__name__)

# A commit hash recorded by publish: git may store a short (7+) or full hash.
_COMMIT_HASH_RE = re.compile(r"^[0-9a-f]{7,40}$")

router = APIRouter(prefix="/run")

_templates_dir = Path(__file__).resolve().parent.parent / "templates"
_templates = Jinja2Templates(directory=str(_templates_dir))

# ---------------------------------------------------------------------------
# Lazy-initialised singleton
# ---------------------------------------------------------------------------

_run_pod_mgr: Optional[RunPodManager] = None
_published_store: Optional[PublishedAppStore] = None
_version_tracker: Optional[VersionTracker] = None


def _get_run_pod_mgr() -> RunPodManager:
    global _run_pod_mgr
    if _run_pod_mgr is None:
        _run_pod_mgr = RunPodManager()
    return _run_pod_mgr


def _get_published_store() -> PublishedAppStore:
    global _published_store
    if _published_store is None:
        _published_store = PublishedAppStore()
    return _published_store


# How long a run pod lookup is reused before asking Kubernetes again. The proxy
# handles every request an app makes, so the lookup can't run each time, but a
# pod IP can be handed to a different pod once its owner is gone. "No pod" is
# remembered more briefly, so a pod that has just started is picked up quickly.
_RUN_POD_IP_TTL_SECONDS = 10.0
_RUN_POD_MISS_TTL_SECONDS = 3.0
_RUN_POD_CACHE_MAX_ENTRIES = 1024
# (looked up at, a run pod exists, its IP if it has one yet)
_run_pod_ips: dict[tuple[str, str], tuple[float, bool, str | None]] = {}
# When an app's run pod was last replaced on purpose. A lookup that began
# before then describes the old pod and must not be remembered.
_run_pod_replaced_at: dict[tuple[str, str], float] = {}


# forget_run_pod runs on a worker thread (a credential restart) while lookups
# finish on the event loop. Checking "was it replaced?" and storing the answer
# must not be split by a replacement, so both happen under this lock.
_run_pod_cache_lock = threading.Lock()


def forget_run_pod(team: str, app_slug: str) -> None:
    """Drop what is remembered about an app's run pod: it has been replaced."""
    key = (team, app_slug)
    with _run_pod_cache_lock:
        _run_pod_replaced_at[key] = time.monotonic()
        _run_pod_ips.pop(key, None)

# Methods the proxy may send a second time after a 502.
_RETRY_METHODS = frozenset({"GET", "HEAD"})


async def _run_pod_lookup(
    team: str, app_slug: str, *, fresh: bool = False, _retry: bool = True
) -> tuple[bool | None, str | None]:
    """Find the app's live run pod by its labels: ``(exists, ip)``.

    *exists* is None when the lookup itself failed. A pod that is still
    starting exists but has no IP yet.
    """
    key = (team, app_slug)
    if not fresh:
        hit = _run_pod_ips.get(key)
        if hit:
            ttl = _RUN_POD_IP_TTL_SECONDS if hit[2] else _RUN_POD_MISS_TTL_SECONDS
            if time.monotonic() - hit[0] < ttl:
                return hit[1], hit[2]
    # An answer is dated from when it was asked for, not when it came back, so
    # a slow lookup can't pass off an old view of the cluster as a new one.
    asked_at = time.monotonic()
    try:
        pod_info = await asyncio.to_thread(_get_run_pod_mgr().find_run_pod, team, app_slug)
    except Exception:
        logger.exception("Failed to look up run pod for %s/%s", team, app_slug)
        newer = _run_pod_ips.get(key)
        if newer and newer[0] > asked_at:
            # A lookup that started after this one succeeded; keep its answer.
            return newer[1], newer[2]
        _run_pod_ips.pop(key, None)
        return None, None
    exists = pod_info is not None
    pod_ip = pod_info.get("pod_ip") if pod_info else None
    with _run_pod_cache_lock:
        replaced = _run_pod_replaced_at.get(key, 0.0) >= asked_at
        if not replaced:
            newer = _run_pod_ips.get(key)
            if newer and newer[0] > asked_at:
                # A lookup that started after this one has already answered.
                return newer[1], newer[2]
            now = time.monotonic()
            if len(_run_pod_ips) >= _RUN_POD_CACHE_MAX_ENTRIES:
                # Any caller can ask about any well-formed name, so keep the
                # cache bounded: drop what has expired, and everything if
                # that isn't enough.
                for stale in [k for k, v in _run_pod_ips.items()
                              if now - v[0] >= _RUN_POD_IP_TTL_SECONDS]:
                    del _run_pod_ips[stale]
                if len(_run_pod_ips) >= _RUN_POD_CACHE_MAX_ENTRIES:
                    _run_pod_ips.clear()
            _run_pod_ips[key] = (asked_at, exists, pod_ip)
            return exists, pod_ip
    # The pod was replaced while this lookup was running, so its answer may
    # describe the old one. Ask again rather than use or remember it.
    if _retry:
        return await _run_pod_lookup(team, app_slug, fresh=True, _retry=False)
    # Replaced again during the retry. A pod is being put in place, so say one
    # exists without an address yet: "no pod" would send the request to the
    # publish-time address, which a restart does not keep current.
    return True, None


def _published_pod_ip(team: str, app_slug: str) -> str | None:
    """The address recorded when the app was published, or None."""
    try:
        published = _get_published_store().get(team, app_slug)
    except Exception:
        logger.exception("Failed to check published store for %s/%s", team, app_slug)
        return None
    return published.get("pod_ip") if published else None


def _get_version_tracker() -> VersionTracker:
    global _version_tracker
    if _version_tracker is None:
        _version_tracker = VersionTracker()
    return _version_tracker


# ---------------------------------------------------------------------------
# Run UI
# ---------------------------------------------------------------------------


@router.get("/{team}/{app_slug}", response_class=HTMLResponse)
async def run_ui(
    request: Request,
    team: str,
    app_slug: str,
) -> HTMLResponse:
    """Render the run-mode page with the app in a full-page iframe."""
    return _templates.TemplateResponse(
        request,
        "run.html",
        context={
            "team": team,
            "app_slug": app_slug,
        },
    )


# ---------------------------------------------------------------------------
# Static-file fallback — path containment
# ---------------------------------------------------------------------------

# team / app_slug become directory names under the repo clone, so they must be
# plain names: no ".", "..", ".git" or anything else that walks the tree.
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def _app_dir(team: str, app_slug: str) -> Path | None:
    """The app's directory in the repo clone, or None for unsafe names."""
    if not (_NAME_RE.fullmatch(team) and _NAME_RE.fullmatch(app_slug)):
        return None
    from ..repo_sync import get_apps_root
    try:
        app_dir = get_apps_root().resolve() / team / app_slug
        # A team or app directory that is itself a symlink (say, a committed
        # "team/leak -> ../.git") would become the trusted root below, so only
        # a real directory at the expected place counts.
        if app_dir.resolve() != app_dir:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return app_dir


def _static_file(app_dir: Path, path: str) -> Path | None:
    """Resolve a client-supplied *path* to a file inside *app_dir*, or None.

    *path* is attacker-controlled (the landing pod holds the platform's
    credentials, and pods can reach this route as guests), so nothing outside
    the app's own directory may be served (#120).
    """
    parts = [part for part in path.split("/") if part] or ["index.html"]
    # Covers "..", "." and dotfiles (.git, .env) in one rule.
    if any(part.startswith(".") for part in parts):
        return None
    try:
        root = app_dir.resolve()
        # resolve() follows symlinks, so a link committed in an app's repo
        # that points outside the app is caught by the containment check too.
        candidate = root.joinpath(*parts).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            return candidate
    # An embedded NUL byte; a symlink loop (RuntimeError before Python 3.13).
    except (OSError, ValueError, RuntimeError):
        pass
    return None


# ---------------------------------------------------------------------------
# HTTP proxy — run pod app traffic
# ---------------------------------------------------------------------------


@router.api_route("/{team}/{app_slug}/proxy/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def run_proxy(
    request: Request,
    team: str,
    app_slug: str,
    path: str,
    identity: UserIdentity = Depends(resolve_identity),
) -> Response:
    """Proxy HTTP requests to the published app.

    Looks for the app's live run pod by its labels first. The address stored
    at publish time is only a fallback for when no run pod exists (the MVP
    path that serves from the build pod): it is never refreshed, so it goes
    stale as soon as the pod it names is replaced (#150).
    Returns 503 if no serving endpoint is available.
    """
    # Names that can't belong to an app stop here: they come straight from the
    # URL and would otherwise become cache keys and label-selector text.
    if not (_NAME_RE.fullmatch(team) and _NAME_RE.fullmatch(app_slug)):
        return _not_published()

    # 1. The app's live run pod.
    pod_exists, pod_ip = await _run_pod_lookup(team, app_slug)

    # 2. Fall back to the address recorded at publish time, but not while a
    # run pod exists and is still starting: by then the stored address names
    # a pod that is gone, and its IP may belong to someone else's pod.
    if not pod_ip and not pod_exists:
        pod_ip = _published_pod_ip(team, app_slug)

    # Try proxying to the pod. A 502 means nothing answered at that address.
    # The pod may have been replaced since the address was looked up, so ask
    # Kubernetes again before falling through to static files.
    if pod_ip:
        resp = await _proxy_to_pod(request, pod_ip, path, identity)
        if resp is None:
            logger.warning("No answer from pod_ip %s for %s/%s", pod_ip, team, app_slug)
            _, fresh_ip = await _run_pod_lookup(team, app_slug, fresh=True)
            # Only repeat a request that is safe to send twice: the app may
            # have acted on the first one before the 502.
            if fresh_ip and fresh_ip != pod_ip and request.method in _RETRY_METHODS:
                resp = await _proxy_to_pod(request, fresh_ip, path, identity)
        if resp is not None:
            return resp

    # 3. Fall back to serving static files from the repo clone (for static apps).
    app_dir = _app_dir(team, app_slug)
    static_file = _static_file(app_dir, path) if app_dir else None
    if static_file:
        from fastapi.responses import FileResponse
        return FileResponse(static_file)

    # 4. App exists in the repo but no running pod —
    # check if a pod is already starting, otherwise create one.
    if app_dir and (app_dir / "sus.json").is_file():
        try:
            import os
            mgr = _get_run_pod_mgr()
            build_image = os.environ.get("SUS_BUILD_IMAGE", "")
            if build_image:
                # Check if a pod for this app is already pending/starting.
                # A pod whose deletion has just begun counts here: whoever is
                # replacing it (publish, rollback) creates the next one.
                existing = recently_created(team, app_slug) or await asyncio.to_thread(
                    mgr.find_run_pod, team, app_slug, include_deleting=True
                )
                # Checked again with no await before the reservation below:
                # another request, a publish or a rollback may have started a
                # pod while the lookup was running.
                if not existing and not recently_created(team, app_slug):
                    # #152: serve the app's active version, not the default
                    # branch. Otherwise replacing the pod after a rollback
                    # silently brings the app back on the latest code while
                    # the version tracker still reports the rolled-back one.
                    commit = None
                    try:
                        active = _get_version_tracker().get_active_version(team, app_slug)
                        candidate = (active or {}).get("commit_hash")
                        if isinstance(candidate, str) and _COMMIT_HASH_RE.fullmatch(candidate):
                            commit = candidate
                        elif candidate:
                            logger.warning(
                                "Ignoring invalid active-version commit %r for %s/%s; using the default branch",
                                candidate,
                                team,
                                app_slug,
                            )
                    except Exception:
                        logger.exception("Failed to read the active version of %s/%s", team, app_slug)
                    logger.info("Auto-creating run pod for %s/%s at %s", team, app_slug, commit or "default branch")
                    # Reserved before the call: other requests run while it is
                    # in flight. create_run_pod releases it if it fails.
                    reservation = mark_created(team, app_slug)
                    try:
                        await asyncio.to_thread(
                            mgr.create_run_pod, team=team, app_slug=app_slug,
                            image=build_image, commit=commit,
                        )
                    except Exception:
                        unmark_created(team, app_slug, reservation)
                        raise
                    _run_pod_ips.pop((team, app_slug), None)

                # Return a loading page that auto-refreshes.
                return _starting_page(team, app_slug)
        except Exception:
            logger.exception("Failed to auto-create run pod for %s/%s", team, app_slug)

    return _not_published()


def _not_published() -> Response:
    return Response(
        content="This app hasn't been published yet. Build it first!",
        status_code=503,
    )


async def _proxy_to_pod(
    request: Request, pod_ip: str, path: str, identity: UserIdentity
) -> Response | None:
    """Proxy the request to *pod_ip*; None if nothing answered there."""
    try:
        resp = await http_proxy(
            request,
            pod_ip=pod_ip,
            pod_port=3000,
            path=f"/{path}" if path else "/",
            identity=identity,
        )
    except Exception:
        logger.warning("Proxy to pod_ip %s failed", pod_ip, exc_info=True)
        return None
    return None if resp.status_code == 502 else resp


def _starting_page(team: str, app_slug: str) -> HTMLResponse:
    """Return a loading page that auto-refreshes while the run pod starts."""
    return HTMLResponse(content=f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Starting {team}/{app_slug}...</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🤨</text></svg>" />
  <meta http-equiv="refresh" content="5" />
  <link rel="stylesheet" href="/static/desktop/theme.css" />
  <style>
    body {{
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      min-height: 100vh; padding: 2rem 1rem;
    }}
    .card {{
      padding: 2.5rem 3rem;
      max-width: 480px; width: 100%; text-align: center;
    }}
    .logo {{ font-size: 2.5rem; margin-bottom: 1rem; }}
    .spinner {{
      width: 40px; height: 40px;
      border: 3px solid var(--line);
      border-top: 3px solid var(--accent);
      border-radius: 50%;
      animation: spin 1s linear infinite;
      margin: 0 auto 1.5rem;
    }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    h1 {{ font-size: 1.25rem; margin-bottom: .5rem; font-weight: 600; }}
    p  {{ color: var(--ink-soft); font-size: .9rem; margin: .25rem 0; }}
    .app-name {{ color: var(--accent); font-weight: 600; }}
    .countdown {{ color: var(--ink-soft); font-size: .8rem; margin-top: 1.5rem; }}
  </style>
  <script>
    // Framed inside a desktop window? Self-mark so theme.css's live
    // `.sus-embedded .back-link` rule hides the back-to-catalog link even if
    // the parent's one-shot neutralize never runs (this page calls window.stop).
    if (window.top !== window.self) document.documentElement.classList.add('sus-embedded');
    const key = 'sus-starting-{team}-{app_slug}';
    const start = parseInt(localStorage.getItem(key) || '0');
    const now = Date.now();
    if (!start) {{ localStorage.setItem(key, now.toString()); }}
    const elapsed = start ? Math.floor((now - start) / 1000) : 0;
    if (elapsed > 300) {{
      localStorage.removeItem(key);
      document.title = 'Failed to start';
      window.stop();
      document.addEventListener('DOMContentLoaded', () => {{
        document.body.innerHTML = `
          <div class="card">
            <div class="logo">😞</div>
            <h1>The app didn't start in time</h1>
            <p>We waited 5 minutes for <span class="app-name">{team}/{app_slug}</span> to start, but it didn't respond.</p>
            <p>This usually means the app has an error or is missing dependencies.</p>
            <p style="margin-top:1.5rem;">
              <a href="/build/{team}/{app_slug}">Open in build mode to investigate</a><br/>
              <a href="/" class="back-link">&larr; Back to catalog</a>
            </p>
          </div>`;
      }});
    }} else {{
      window.addEventListener('load', () => {{
        document.getElementById('elapsed').textContent = elapsed + 's';
      }});
    }}
  </script>
</head>
<body>
  <div class="card">
    <div class="logo">🤨</div>
    <div class="spinner"></div>
    <h1>Starting <span class="app-name">{team}/{app_slug}</span></h1>
    <p>The app is being prepared. This usually takes 30-90 seconds.</p>
    <p class="countdown">Waiting <span id="elapsed">0s</span> · Auto-refreshing every 5 seconds</p>
  </div>
</body>
</html>""")
