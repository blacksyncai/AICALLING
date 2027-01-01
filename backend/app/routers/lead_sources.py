"""
Lead sources: per-account URLs that Zillow (via Zapier), Zillow Home Loans, Realtor.com or any lead provider posts
new leads to, so the account's agent calls each lead within seconds. Managed in Integrations.
"""

from __future__ import annotations

import hmac
import json
import uuid
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select

from app.models.agent import Agent
from app.models.lead_sources import LeadSource
from app.services import lead_intake
from app.services.auth import CtxDep, DbDep, ManagerDep

router = APIRouter(prefix="/api/lead-sources", tags=["lead-sources"])
hooks = APIRouter(tags=["lead-sources"])
MAX_BODY = 64_000


def _out(row: LeadSource) -> dict:
    return {"id": str(row.id), "source": row.source, "name": row.name, "url": f"/api/hooks/leads/{row.token}",
            "agent_id": str(row.agent_id) if row.agent_id else None, "active": row.active, "received": row.received or 0,
            "last_received_at": row.last_received_at.isoformat() if row.last_received_at else None,
            "last_error": row.last_error,
            # Google Ads lead forms ask for a key; the same secret as the URL, checked on every lead.
            "key": row.token if row.source == "google_ads" else None}


class SourceIn(BaseModel):
    source: str = "zillow"
    agent_id: uuid.UUID | None = None
    name: str = ""


class SourcePatch(BaseModel):
    agent_id: uuid.UUID | None = None
    active: bool | None = None
    name: str | None = None
    new_url: bool = False


async def _agent_ok(db, org_id, agent_id) -> None:
    if agent_id is None:
        return
    agent = await db.get(Agent, agent_id)
    if not agent or agent.org_id != org_id:
        raise HTTPException(status_code=404, detail="Agent not found")


async def _own(db, org_id, source_id: uuid.UUID) -> LeadSource:
    row = await db.get(LeadSource, source_id)
    if not row or row.org_id != org_id:
        raise HTTPException(status_code=404, detail="Lead source not found")
    return row


@router.get("")
async def list_sources(ctx: CtxDep, db: DbDep):
    rows = (await db.execute(select(LeadSource).where(LeadSource.org_id == ctx.org.id)
                             .order_by(LeadSource.created_at))).scalars().all()
    return {"sources": [_out(r) for r in rows],
            "kinds": [{"key": k, "name": v["name"]} for k, v in lead_intake.SOURCES.items()]}


@router.post("", status_code=201)
async def create_source(body: SourceIn, ctx: ManagerDep, db: DbDep):
    if body.source not in lead_intake.SOURCES:
        raise HTTPException(status_code=400, detail="Unknown lead source")
    await _agent_ok(db, ctx.org.id, body.agent_id)
    row = LeadSource(org_id=ctx.org.id, source=body.source, agent_id=body.agent_id, token=lead_intake.new_token(),
                     name=(body.name.strip() or lead_intake.SOURCES[body.source]["name"])[:120])
    db.add(row)
    await db.commit()
    return _out(row)


@router.patch("/{source_id}")
async def update_source(source_id: uuid.UUID, body: SourcePatch, ctx: ManagerDep, db: DbDep):
    row = await _own(db, ctx.org.id, source_id)
    if "agent_id" in body.model_fields_set:
        await _agent_ok(db, ctx.org.id, body.agent_id)
        row.agent_id = body.agent_id
    if body.active is not None:
        row.active = body.active
    if body.name is not None and body.name.strip():
        row.name = body.name.strip()[:120]
    if body.new_url:
        row.token = lead_intake.new_token()
    await db.commit()
    return _out(row)


@router.delete("/{source_id}", status_code=204)
async def delete_source(source_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    await db.delete(await _own(db, ctx.org.id, source_id))
    await db.commit()


@hooks.post("/api/hooks/leads/{token}")
async def receive_lead(token: str, request: Request, db: DbDep):
    """A lead from Zillow (via Zapier), a form or any lead provider: JSON or form-encoded. No login: the URL is
    the secret."""
    row = (await db.execute(select(LeadSource).where(LeadSource.token == token))).scalars().first() if len(token) >= 20 else None
    if not row:
        return JSONResponse({"error": "not_found", "message": "Unknown lead URL."}, status_code=404)
    if not row.active:
        return JSONResponse({"error": "paused", "message": "This lead source is paused in BlackSync."}, status_code=409)
    data = await request.body()
    if len(data) > MAX_BODY:
        return JSONResponse({"error": "too_large", "message": "Lead is too large."}, status_code=413)
    text = data.decode("utf-8", "replace").strip()
    raw: object = None
    if text.startswith(("{", "[")):
        try:
            raw = json.loads(text)
        except ValueError:
            raw = None
    elif text:
        raw = dict(parse_qsl(text, keep_blank_values=False))
    if isinstance(raw, list):
        raw = raw[0] if raw and isinstance(raw[0], dict) else None
    if not isinstance(raw, dict) or not raw:
        return JSONResponse({"error": "invalid_payload", "message": "Send the lead as JSON or a form post."}, status_code=400)
    if row.source == "google_ads" and "google_key" in raw and not hmac.compare_digest(str(raw.get("google_key") or ""), row.token):
        return JSONResponse({"error": "bad_key", "message": "The key in Google Ads doesn't match this lead source."}, status_code=403)
    status, out = await lead_intake.receive(db, row, raw)
    return JSONResponse(out, status_code=status)
