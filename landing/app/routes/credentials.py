"""Credentials page — operators add credentials and choose which apps use them.

Stored values are never rendered, pre-filled or returned: an edit form shows
the key names only, and a field left empty keeps what is stored.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..credentials import CredentialError, CredentialStore, normalise_apps
from ..deps import require_operator

logger = logging.getLogger(__name__)


async def require_same_origin(request: Request) -> None:
    """Refuse a state-changing request that another site sent.

    Browsers label every request with where it came from. This stops a page
    on another site from submitting these forms with the operator's session.
    It does not stop script served from this origin (apps are; see #154).
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    origin = request.headers.get("origin")
    if origin and origin != "null":
        host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
        if urlparse(origin).netloc != host:
            raise HTTPException(status_code=403, detail="cross-site request refused")
    elif origin == "null":
        raise HTTPException(status_code=403, detail="cross-site request refused")


router = APIRouter(
    prefix="/credentials",
    dependencies=[Depends(require_operator), Depends(require_same_origin)],
)

_templates_dir = Path(__file__).resolve().parent.parent / "templates"
_templates = Jinja2Templates(directory=str(_templates_dir))

_store: CredentialStore | None = None

# Blank rows offered for new keys on each form.
_NEW_ROWS = 4


def _get_store() -> CredentialStore:
    global _store
    if _store is None:
        _store = CredentialStore()
    return _store


def _catalog_apps() -> list[str]:
    """Published apps as ``team/app``, for the binding checkboxes."""
    try:
        from ..catalog import scan_apps
        from ..repo_sync import get_apps_root

        apps = scan_apps(root=get_apps_root())
        return sorted({f"{a['team']}/{a['slug']}" for a in apps})
    except Exception:
        logger.warning("Could not read the app catalog for the credentials page", exc_info=True)
        return []


def _apps_from_form(form) -> list[str]:
    apps = [str(a) for a in form.getlist("apps")]
    extra = str(form.get("other_apps", ""))
    apps.extend(part for part in extra.replace("\n", ",").split(","))
    return apps


def _expected_id(form) -> str | None:
    """The id of the credential the form was opened for, if the form sent one."""
    value = form.get("credential_id")
    return None if value is None else str(value)


def _new_values_from_form(form) -> dict[str, str]:
    """Key/value pairs typed into the "new key" rows."""
    values: dict[str, str] = {}
    for key, value in zip(form.getlist("new_key"), form.getlist("new_value")):
        key = str(key).strip()
        if not key:
            continue
        if key in values:
            raise CredentialError(f"“{key}” is listed twice.")
        values[key] = str(value)
    return values


def _problem(exc: Exception) -> tuple[str, int]:
    if isinstance(exc, CredentialError):
        return str(exc), exc.status
    # Deliberately generic: a Kubernetes error body can echo what was sent.
    logger.error("Credential operation failed: %s", type(exc).__name__)
    return "The cluster refused the change. Check the landing app's logs and permissions.", 502


async def _restart_apps(apps: list[str]) -> list[str]:
    """Restart the run pods of *apps* so they pick up a change.

    Returns the apps that could not be restarted.
    """
    if not apps:
        return []
    from ..credential_restart import restart_run_pods

    return await asyncio.to_thread(restart_run_pods, apps)


def _notice(saved: str, failed: list[str]) -> str:
    if failed:
        return saved + " Could not restart: " + ", ".join(failed) + ". Restart those apps to apply it."
    return saved


async def _restart_after_failure(exc: Exception, message: str) -> str:
    """A change that failed part-way may still have changed what apps receive."""
    affected = getattr(exc, "affected", None)
    if not affected:
        return message
    failed = await _restart_apps(affected)
    if failed:
        return message + " Could not restart: " + ", ".join(failed) + "."
    return message + " The apps using it were restarted."


async def _render_list(request: Request, *, error: str = "", notice: str = "",
                       status_code: int = 200, form: dict | None = None) -> HTMLResponse:
    try:
        credentials = await asyncio.to_thread(_get_store().list)
    except Exception as exc:
        message, _ = _problem(exc)
        credentials, error = [], error or message
        status_code = status_code if status_code != 200 else 502
    form = form or {}
    catalog = _catalog_apps()
    chosen = form.get("apps", [])
    # A chosen app with no checkbox to show it (the catalog could not be read)
    # goes into the text field, so resubmitting does not drop it.
    stray = [a for a in chosen if a not in catalog]
    other_apps = ", ".join(p for p in [form.get("other_apps", "").strip(), *stray] if p)
    return _templates.TemplateResponse(
        request, "credentials.html",
        context={
            "credentials": credentials,
            "catalog_apps": catalog,
            "chosen": chosen,
            "other_apps": other_apps,
            "new_rows": range(_NEW_ROWS),
            "error": error,
            "notice": notice,
            "form": form,
            "pending": _pending_restarts(),
        },
        status_code=status_code,
    )


def _pending_restarts() -> list[str]:
    from ..credential_restart import pending_restarts

    return pending_restarts()


@router.get("", response_class=HTMLResponse)
async def credentials_page(request: Request, saved: str = "") -> HTMLResponse:
    notices = {
        "created": "Credential added.",
        "updated": "Credential saved.",
        "deleted": "Credential deleted.",
    }
    return await _render_list(request, notice=notices.get(saved, ""))


# Two path segments, so it can never be mistaken for a credential's own page
# ("Restart Pending" is a valid credential name).
@router.post("/pending/restart", response_model=None)
async def credentials_restart_pending(request: Request):
    """Try again to restart the apps whose restart failed earlier."""
    apps = _pending_restarts()
    failed = await _restart_apps(apps)
    if failed:
        return await _render_list(
            request, error="Still could not restart: " + ", ".join(failed) + ".", status_code=502)
    return await _render_list(request, notice="Restarted: " + ", ".join(apps) + "." if apps
                              else "Nothing is waiting for a restart.")


@router.post("", response_model=None)
async def credentials_create(request: Request):
    form = await request.form()
    display_name = str(form.get("display_name", ""))
    description = str(form.get("description", ""))
    try:
        values = _new_values_from_form(form)
        apps = _apps_from_form(form)
        await asyncio.to_thread(
            _get_store().create, display_name, description, values, apps
        )
    except Exception as exc:
        message, status = _problem(exc)
        # Send back what was typed, except the values.
        return await _render_list(
            request, error=message, status_code=status,
            form={"display_name": display_name, "description": description,
                  "apps": [str(a) for a in form.getlist("apps")],
                  "other_apps": str(form.get("other_apps", ""))},
        )
    # An app that is already running only sees the credential after a restart.
    failed = await _restart_apps(normalise_apps(apps))
    if failed:
        return await _render_list(request, notice=_notice("Credential added.", failed))
    return RedirectResponse(url="/credentials?saved=created", status_code=303)


async def _render_edit(request: Request, name: str, *, error: str = "",
                       status_code: int = 200, submitted: list[str] | None = None) -> HTMLResponse:
    """The edit form. *submitted* is the app list from a rejected save, shown
    again so that fixing one field does not quietly drop the bindings."""
    credential = await asyncio.to_thread(_get_store().get, name)
    if credential is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    catalog = _catalog_apps()
    chosen = credential["apps"] if submitted is None else submitted
    return _templates.TemplateResponse(
        request, "credential_edit.html",
        context={
            "credential": credential,
            "catalog_apps": catalog,
            "chosen": chosen,
            "other_apps": ", ".join(a for a in chosen if a not in catalog),
            "new_rows": range(_NEW_ROWS),
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/{name}", response_class=HTMLResponse)
async def credential_edit_page(request: Request, name: str) -> HTMLResponse:
    try:
        return await _render_edit(request, name)
    except HTTPException:
        raise
    except Exception as exc:
        message, status = _problem(exc)
        return await _render_list(request, error=message, status_code=status)


@router.post("/{name}", response_model=None)
async def credential_update(request: Request, name: str):
    form = await request.form()
    try:
        set_values = _new_values_from_form(form)
        remove_keys = [str(k) for k in form.getlist("remove")]
        # Existing keys: a non-empty field replaces the stored value.
        for key, value in zip(form.getlist("key"), form.getlist("value")):
            key, value = str(key), str(value)
            if key in remove_keys or value == "":
                continue
            if key in set_values:
                raise CredentialError(f"“{key}” is listed twice.")
            set_values[key] = value
        affected = await asyncio.to_thread(
            _get_store().update, name,
            str(form.get("display_name", "")), str(form.get("description", "")),
            set_values, remove_keys, _apps_from_form(form),
            _expected_id(form),
        )
    except Exception as exc:
        message, status = _problem(exc)
        if status == 404 and not getattr(exc, "affected", None):
            raise HTTPException(status_code=404, detail="Credential not found")
        # Even a "not found" can follow saved values (the index vanished
        # after the Secret was written), so restart first.
        message = await _restart_after_failure(exc, message)
        try:
            submitted = [a.strip() for a in _apps_from_form(form) if a.strip()]
            # If the save was refused because the credential was replaced or
            # deleted, the form that comes back is for a different credential.
            # Show that one's own app list: pre-filling the old form's choices
            # would put them one click from being saved onto the newcomer.
            if status == 409:
                submitted = None
            return await _render_edit(
                request, name, error=message, status_code=status, submitted=submitted
            )
        except Exception:
            # The credential can't be loaded either (deleted, or the cluster
            # is refusing reads): show the problem on the list page.
            return await _render_list(request, error=message, status_code=status)
    failed = await _restart_apps(affected)
    if failed:
        return await _render_list(request, notice=_notice("Credential saved.", failed))
    return RedirectResponse(url="/credentials?saved=updated", status_code=303)


@router.post("/{name}/delete", response_model=None)
async def credential_delete(request: Request, name: str):
    form = await request.form()
    try:
        affected = await asyncio.to_thread(_get_store().delete, name, _expected_id(form))
    except Exception as exc:
        message, status = _problem(exc)
        message = await _restart_after_failure(exc, message)
        return await _render_list(request, error=message, status_code=status)
    failed = await _restart_apps(affected)
    if failed:
        return await _render_list(request, notice=_notice("Credential deleted.", failed))
    return RedirectResponse(url="/credentials?saved=deleted", status_code=303)
