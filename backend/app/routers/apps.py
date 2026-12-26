"""
Apps connected through Nango that aren't CRMs (Google Calendar, Outlook, Calendly, Gmail, Zoom): list, connect
(Nango Connect popup), settings and disconnect. See app/services/apps.py.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.config import settings
from app.models.apps import AppConnection
from app.services import apps
from app.services.auth import CtxDep, DbDep, ManagerDep
from app.services.crm.http import CrmError, nango

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/apps", tags=["integrations"])

NANGO_CALLBACK = "https://api.nango.dev/oauth/callback"


@router.get("/oauth/callback", include_in_schema=False)
async def oauth_callback(request: Request):
    """Nango's custom callback URL: Google, Microsoft, Zoom etc. send the user back to blacksync.si (so their
    sign-in screens name our domain, not nango.dev), and we pass everything straight on to Nango."""
    q = request.url.query
    return RedirectResponse(NANGO_CALLBACK + (f"?{q}" if q else ""), status_code=308)


def _app(key: str) -> dict:
    if key not in apps.APPS:
        raise HTTPException(status_code=404, detail="Unknown app")
    return apps.APPS[key]


def conn_dict(c: AppConnection) -> dict:
    return {"app": c.app, "label": c.account_label, "status": c.status, "settings": c.settings or {},
            "created_at": c.created_at.isoformat() if c.created_at else None}


async def list_apps(db, org_id) -> list[dict]:
    enabled = await apps.enabled_integrations() if settings.nango_secret_key else {}
    rows = {c.app: c for c in (await db.execute(select(AppConnection).where(AppConnection.org_id == org_id))).scalars()}
    out = []
    for key, meta in apps.APPS.items():
        c = rows.get(key)
        out.append({"key": key, "name": meta["name"], "category": meta["category"], "description": meta["description"],
                    "enabled": key in enabled, "connection": conn_dict(c) if c else None})
    return out


@router.get("")
async def get_apps(ctx: CtxDep, db: DbDep):
    return {"apps": await list_apps(db, ctx.org.id), "nango_enabled": bool(settings.nango_secret_key)}


@router.post("/{key}/session")
async def session(key: str, ctx: ManagerDep, db: DbDep):
    """A short-lived Nango Connect session for the sign-in popup."""
    meta = _app(key)
    integration = (await apps.enabled_integrations()).get(key)
    if not integration:
        raise HTTPException(status_code=400, detail=f"{meta['name']} isn't switched on for BlackSync yet.")
    try:
        res = await nango("POST", "/connect/sessions", json={
            "end_user": {"id": str(ctx.user.id), "email": ctx.user.email or None},
            "organization": {"id": str(ctx.org.id), "display_name": ctx.org.name},
            "allowed_integrations": [integration]})
    except CrmError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"token": (res.get("data") or {}).get("token"), "integration": integration}


class DoneIn(BaseModel):
    connection_id: str = Field(min_length=1, max_length=200)


@router.post("/{key}/complete")
async def complete(key: str, body: DoneIn, ctx: ManagerDep, db: DbDep):
    """Save the connection once the popup finishes (checked against Nango first)."""
    meta = _app(key)
    integration = (await apps.enabled_integrations()).get(key)
    if not integration:
        raise HTTPException(status_code=400, detail=f"{meta['name']} isn't switched on for BlackSync yet.")
    try:
        info = await nango("GET", f"/connection/{body.connection_id}", params={"provider_config_key": integration})
    except CrmError as exc:
        raise HTTPException(status_code=400, detail=f"Couldn't find that {meta['name']} connection.") from exc
    owner = (info.get("end_user") or {}).get("id") or ""
    org_tag = (info.get("end_user") or {}).get("organization_id") or (info.get("organization") or {}).get("id") or ""
    if owner and owner != str(ctx.user.id) and org_tag != str(ctx.org.id):
        raise HTTPException(status_code=403, detail="That connection belongs to someone else.")
    c = (await db.execute(select(AppConnection).where(AppConnection.org_id == ctx.org.id,
                                                      AppConnection.app == key))).scalar_one_or_none()
    if c is None:
        c = AppConnection(org_id=ctx.org.id, app=key, nango_integration=integration,
                          nango_connection_id=body.connection_id, connected_by=ctx.user.id)
        db.add(c)
    c.nango_integration, c.nango_connection_id, c.status = integration, body.connection_id, "connected"
    c.account_label = (await apps.who(c))[:255]
    await db.commit()
    await db.refresh(c)
    log.info("app_connected", app=key, org_id=str(ctx.org.id))
    return conn_dict(c)


class SettingsIn(BaseModel):
    calendar_id: str | None = Field(default=None, max_length=255)
    minutes: int | None = Field(default=None, ge=10, le=240)
    start_hour: int | None = Field(default=None, ge=0, le=23)
    end_hour: int | None = Field(default=None, ge=1, le=24)
    days: list[int] | None = None
    video: str | None = Field(default=None, pattern="^(auto|zoom|meet|teams|none)$")
    notice_hours: int | None = Field(default=None, ge=0, le=168)
    send_followups: bool | None = None


@router.patch("/{key}/settings")
async def update_settings(key: str, body: SettingsIn, ctx: ManagerDep, db: DbDep):
    _app(key)
    c = await apps.get(db, ctx.org.id, key)
    if not c:
        raise HTTPException(status_code=404, detail="Not connected")
    changes = body.model_dump(exclude_none=True)
    if "days" in changes:
        changes["days"] = sorted({d for d in changes["days"] if 0 <= d <= 6})
    s = {**(c.settings or {}), **changes}
    if int(s.get("end_hour") or 17) <= int(s.get("start_hour") or 9):
        raise HTTPException(status_code=400, detail="The day has to end after it starts.")
    c.settings = s
    await db.commit()
    return conn_dict(c)


@router.delete("/{key}")
async def disconnect(key: str, ctx: ManagerDep, db: DbDep):
    _app(key)
    c = (await db.execute(select(AppConnection).where(AppConnection.org_id == ctx.org.id,
                                                      AppConnection.app == key))).scalar_one_or_none()
    if not c:
        return {"ok": True}
    try:
        await nango("DELETE", f"/connection/{c.nango_connection_id}",
                    params={"provider_config_key": c.nango_integration})
    except CrmError as exc:
        log.warning("app_disconnect_nango_failed", app=key, error=str(exc)[:200])
    await db.delete(c)
    await db.commit()
    return {"ok": True}
