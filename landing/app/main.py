"""SUS Landing Page — FastAPI application."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from .catalog import scan_apps
from .cleanup import start_cleanup_loop
from .deps import get_identity_provider, resolve_identity
from .identity import UserIdentity
from .pods import BuildPodManager
from .analytics import AnalyticsTracker
from .middleware import AnalyticsMiddleware
from .routes.analytics import router as analytics_router
from .routes.auth import router as auth_router
from .routes.build import router as build_router
from .routes.credentials import router as credentials_router
from .routes.mcp import router as mcp_router
from .routes.run import router as run_router
from .routes.sessions import router as sessions_router
from .routes.skills import router as skills_router
from .routes.debug import router as debug_router
from .routes.secrets import router as secrets_router
from .routes.setup import router as setup_router
from .routes.versions import router as versions_router
from .sessions import SessionStore

# ---------------------------------------------------------------------------
# Application & templates
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Run the background tasks for the lifetime of the app."""
    # Repo sync — clone/pull the monorepo for the catalog.
    from .repo_sync import start_sync_loop

    tasks = [
        asyncio.create_task(start_sync_loop()),
        # Idle pod cleanup.
        asyncio.create_task(start_cleanup_loop(BuildPodManager(), SessionStore())),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="SUS Landing Page", version="0.1.0", lifespan=_lifespan)
app.include_router(analytics_router)
app.include_router(auth_router)
app.include_router(build_router)
app.include_router(credentials_router)
app.include_router(debug_router)
app.include_router(mcp_router)
app.include_router(run_router)
app.include_router(secrets_router)
app.include_router(sessions_router)
app.include_router(setup_router)
app.include_router(skills_router)
app.include_router(versions_router)

# Analytics middleware — tracks page views automatically.
_analytics_tracker = AnalyticsTracker()
app.add_middleware(AnalyticsMiddleware, tracker=_analytics_tracker)


# No-cache middleware — disable browser caching on dynamic responses.
from starlette.middleware.base import BaseHTTPMiddleware

class NoCacheMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static"):
            # Static assets: `no-cache` (always revalidate, but get 304s from
            # StaticFiles' ETag/Last-Modified) rather than no-store. Not
            # header-less — that falls into heuristic freshness and, since the
            # asset URLs aren't content-hashed, could pair new HTML with a stale
            # cached script.
            response.headers["Cache-Control"] = "no-cache"
        elif path not in ("/healthz", "/readyz"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

app.add_middleware(NoCacheMiddleware)


_templates_dir = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_templates_dir))

# Static assets (the vintage-Mac desktop CSS/JS live under static/).
from fastapi.staticfiles import StaticFiles

_static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

# Identity resolution lives in ``deps`` to avoid circular imports; the names
# are re-exported here for backward compatibility (e.g. ``routes.auth``).
__all__ = ["app", "get_identity_provider", "resolve_identity"]

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# New app creation
# ---------------------------------------------------------------------------

@app.get("/new", response_class=HTMLResponse)
async def new_app_form(request: Request) -> HTMLResponse:
    # Get existing categories from the catalog for the dropdown.
    existing_categories = set()
    for a in scan_apps():
        existing_categories.add(a.get("team", ""))
    categories = sorted(c for c in existing_categories if c)
    return templates.TemplateResponse(request, "new_app.html",
        context={"categories": categories})


@app.post("/new", response_model=None)
async def new_app_create(
    request: Request,
    app_name: str = Form(...),
    app_description: str = Form(""),
    category: str = Form(...),
    new_category: str = Form(""),
):
    import re
    from fastapi.responses import RedirectResponse

    name = app_name.strip()
    # Use new_category if "new" was selected, otherwise use the dropdown value.
    team = new_category.strip() if category == "__new__" else category.strip()

    if not name:
        categories = sorted(set(a.get("team", "") for a in scan_apps()) - {""})
        return templates.TemplateResponse(request, "new_app.html",
            context={"error": "App name is required.", "app_name": name,
                      "app_description": app_description, "categories": categories})

    if not team:
        categories = sorted(set(a.get("team", "") for a in scan_apps()) - {""})
        return templates.TemplateResponse(request, "new_app.html",
            context={"error": "Category is required.", "app_name": name,
                      "app_description": app_description, "categories": categories})

    # Generate slugs.
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    team_slug = re.sub(r'[^a-z0-9]+', '-', team.lower()).strip('-')

    if not slug:
        categories = sorted(set(a.get("team", "") for a in scan_apps()) - {""})
        return templates.TemplateResponse(request, "new_app.html",
            context={"error": "Invalid app name.", "app_name": name,
                      "app_description": app_description, "categories": categories})

    from urllib.parse import urlencode
    params = urlencode({"app_name": name, "app_description": app_description})
    return RedirectResponse(
        url=f"/build/{team_slug}/{slug}?{params}",
        status_code=303,
    )


@app.get("/healthz", status_code=200)
async def healthz() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok"}


@app.get("/readyz", status_code=200)
async def readyz() -> dict[str, str]:
    """Readiness probe."""
    return {"status": "ok"}


@app.get("/api/catalog")
async def api_catalog(
    identity: UserIdentity = Depends(resolve_identity),
    q: str | None = None,
    tags: list[str] = Query(default=[]),
) -> list[dict[str, Any]]:
    """Return the discovered app catalog as JSON."""
    return scan_apps(
        user_groups=list(identity.groups) if identity.groups else None,
        query=q or None,
        tags=tags or None,
    )


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    identity: UserIdentity = Depends(resolve_identity),
    q: str | None = None,
    tags: list[str] = Query(default=[]),
) -> HTMLResponse:
    """Render the landing page with the app catalog."""
    catalog = scan_apps(
        user_groups=list(identity.groups) if identity.groups else None,
        query=q or None,
        tags=tags or None,
    )
    # Check setup status for the banner.
    setup_complete = False
    try:
        from .api_key import APIKeyManager
        from .git_token import GitTokenManager
        from .repo_config import RepoConfigManager
        setup_complete = (
            APIKeyManager().is_configured()
            and GitTokenManager().is_configured()
            and RepoConfigManager().is_configured()
        )
    except Exception:
        pass

    return templates.TemplateResponse(
        request,
        "index.html",
        context={
            "identity": identity,
            "catalog": catalog,
            "query": q or "",
            "setup_complete": setup_complete,
        },
    )
