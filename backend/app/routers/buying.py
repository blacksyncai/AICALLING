"""
Buying signals: the app reports a few steps toward buying credits (POST /api/track), and admins see each account's
timeline and the open sales alerts. See services/buying_signals.py.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import buying_signals
from app.services.auth import AdminDep, CtxDep, DbDep

router = APIRouter(tags=["buying-signals"])


class TrackIn(BaseModel):
    event: str
    pack: str | None = Field(default=None, max_length=64)


@router.post("/api/track", status_code=204)
async def track(body: TrackIn, ctx: CtxDep, db: DbDep):
    if body.event not in buying_signals.FRONTEND_KINDS:
        raise HTTPException(status_code=400, detail="Unknown event")
    await buying_signals.record(db, ctx, body.event, {"pack": body.pack} if body.pack else None)


@router.get("/api/admin/buying-signals")
async def sales_alerts(_: AdminDep, db: DbDep):
    return {"alerts": await buying_signals.alerts(db)}


@router.get("/api/admin/orgs/{org_id}/buying-timeline")
async def buying_timeline(org_id: uuid.UUID, _: AdminDep, db: DbDep, days: int = 30):
    from app.models.account import Organization

    if not await db.get(Organization, org_id):
        raise HTTPException(status_code=404, detail="Account not found")
    return {"events": await buying_signals.timeline(db, org_id, days=max(1, min(days, 365)))}
