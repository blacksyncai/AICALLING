"""
Public API v1 — for Zapier, Make, n8n or your own code. Authenticate with an
account API key: `Authorization: Bearer bsk_…` (create one under Integrations).
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select

from app.services.billing.credits import exact, exact_balance_milli
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.routers.calls import call_to_dict
from app.routers.contacts import contact_to_dict
from app.services.accounts import InsufficientCredits, emit_event
from app.services.auth import ApiOrgDep, DbDep
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/v1", tags=["public api"])


class ContactCreate(BaseModel):
    name: str = ""
    phone: str
    email: str = ""
    company: str = ""
    role: str = ""
    notes: str = ""
    tags: list[str] = []
    campaign_id: uuid.UUID | None = None
    # Optional: have this agent call the contact right away.
    call_with_agent_id: uuid.UUID | None = None


class CallCreate(BaseModel):
    agent_id: uuid.UUID
    to_phone: str | None = None
    contact_id: uuid.UUID | None = None


async def _agent(db, org, agent_id: uuid.UUID) -> Agent:
    agent = await db.get(Agent, agent_id)
    if not agent or agent.org_id != org.id:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _place_call(db, org, agent: Agent, lead: Lead | None, to_phone: str | None) -> CallLog:
    from app.services.outbound_call import CallSetupError, call_service

    try:
        return await call_service.dispatch_call(lead, db, agent=agent, to_phone=to_phone)
    except InsufficientCredits as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except (CallSetupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/me")
async def whoami(org: ApiOrgDep):
    """Check a key works (used by Zapier's connection test)."""
    return {"account_id": str(org.id), "account_name": org.name, "credits_balance": exact(exact_balance_milli(org)),
            "unlimited_credits": org.unlimited_credits}


@router.get("/agents")
async def list_agents(org: ApiOrgDep, db: DbDep):
    agents = (await db.execute(select(Agent).where(Agent.org_id == org.id).order_by(Agent.created_at))).scalars()
    return {"agents": [{"id": str(a.id), "name": a.name, "status": a.status} for a in agents]}


@router.get("/campaigns")
async def list_campaigns(org: ApiOrgDep, db: DbDep):
    rows = (await db.execute(select(Campaign).where(Campaign.org_id == org.id)
                             .order_by(Campaign.created_at.desc()))).scalars()
    return {"campaigns": [{"id": str(c.id), "name": c.name, "status": c.status} for c in rows]}


@router.get("/contacts")
async def list_contacts(org: ApiOrgDep, db: DbDep, phone: str | None = None,
                        limit: int = Query(default=50, ge=1, le=200)):
    stmt = select(Lead).where(Lead.org_id == org.id)
    if phone:
        stmt = stmt.where(Lead.phone == normalize_phone(phone))
    rows = (await db.execute(stmt.order_by(Lead.created_at.desc()).limit(limit))).scalars()
    return {"contacts": [contact_to_dict(l) for l in rows]}


@router.post("/contacts", status_code=201)
async def create_contact(body: ContactCreate, org: ApiOrgDep, db: DbDep):
    """Add a contact (e.g. a new form fill), optionally to a campaign, optionally calling them now."""
    phone = normalize_phone(body.phone)
    if len(phone) < 11:
        raise HTTPException(status_code=400, detail="Enter a valid phone number, e.g. +14155550123.")
    campaign = None
    if body.campaign_id:
        campaign = await db.get(Campaign, body.campaign_id)
        if not campaign or campaign.org_id != org.id:
            raise HTTPException(status_code=404, detail="Campaign not found")
    agent = await _agent(db, org, body.call_with_agent_id) if body.call_with_agent_id else None
    lead = Lead(
        id=uuid.uuid4(), org_id=org.id, name=body.name.strip() or phone, phone=phone, email=body.email.strip(),
        company=body.company.strip(), role=body.role.strip(), notes=body.notes.strip() or None,
        tags=[t.strip() for t in body.tags if t.strip()][:20] or None,
        campaign_id=campaign.id if campaign else None, intent_source="api", status="new",
    )
    db.add(lead)
    if campaign:
        campaign.total_targets = (campaign.total_targets or 0) + 1
    await db.commit()
    data = contact_to_dict(lead, campaign.name if campaign else None)
    await emit_event(org.id, "contact.created", data)
    if agent:
        call = await _place_call(db, org, agent, lead, None)
        data["call_id"] = str(call.id)
    return data


@router.post("/calls", status_code=201)
async def create_call(body: CallCreate, org: ApiOrgDep, db: DbDep):
    """Have an agent call a contact (contact_id) or any number (to_phone) now."""
    agent = await _agent(db, org, body.agent_id)
    lead = None
    if body.contact_id:
        lead = await db.get(Lead, body.contact_id)
        if not lead or lead.org_id != org.id:
            raise HTTPException(status_code=404, detail="Contact not found")
    elif not body.to_phone:
        raise HTTPException(status_code=400, detail="Send contact_id or to_phone.")
    call = await _place_call(db, org, agent, lead, body.to_phone)
    return {"call_id": str(call.id), "status": call.status, "to_phone": call.to_phone}


@router.get("/calls")
async def list_calls(org: ApiOrgDep, db: DbDep, limit: int = Query(default=25, ge=1, le=100)):
    rows = (await db.execute(
        select(CallLog, Lead, Agent, Campaign)
        .outerjoin(Lead, Lead.id == CallLog.lead_id)
        .outerjoin(Agent, Agent.id == CallLog.agent_id)
        .outerjoin(Campaign, Campaign.id == CallLog.campaign_id)
        .where(CallLog.org_id == org.id).order_by(CallLog.started_at.desc()).limit(limit)
    )).all()
    return {"calls": [call_to_dict(c, l, a, cp) for c, l, a, cp in rows]}


@router.get("/calls/{call_id}")
async def get_call(call_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    row = (await db.execute(
        select(CallLog, Lead, Agent, Campaign)
        .outerjoin(Lead, Lead.id == CallLog.lead_id)
        .outerjoin(Agent, Agent.id == CallLog.agent_id)
        .outerjoin(Campaign, Campaign.id == CallLog.campaign_id)
        .where(CallLog.org_id == org.id, CallLog.id == call_id)
    )).first()
    if not row:
        raise HTTPException(status_code=404, detail="Call not found")
    return call_to_dict(*row, full=True)


# ── Skip trace (property owner lookup) ────────────────────────────────────────
# BlackSync's own skip-trace API: same lookups, credits and pricing as Lead Finder in the app. Responses never
# name the data provider.


class SkipTraceRequest(BaseModel):
    address: str = ""  # one line, e.g. "123 Main St, Erie, PA 16503" — or the four fields below
    street: str = ""
    city: str = ""
    state: str = ""
    zip: str = ""
    # The per-lookup price (cents) you accept once the free and prepaid lookups are used up.
    max_price_cents: int | None = None


class SkipTraceBatch(BaseModel):
    addresses: list[SkipTraceRequest]
    max_price_cents: int | None = None


async def _owner_ctx(db, org):
    """An API key acts for the account itself (no signed-in person), so accounts without members work too."""
    from types import SimpleNamespace

    from app.services.auth import Context

    return Context(user=SimpleNamespace(id=None, is_superadmin=False), org=org, role="api")


def _addr_fields(a: SkipTraceRequest) -> dict:
    from app.services import lead_finder as lf

    parts = {"street": a.street.strip(), "city": a.city.strip(), "state": a.state.strip(), "zip": a.zip.strip()}
    if a.address.strip() and not parts["street"]:
        p = lf.parse_full_address(a.address.strip()[:400])
        parts = {k: str(p.get(k) or "") for k in parts}
    if not parts["street"]:
        raise HTTPException(status_code=400, detail="Give the property address: `address`, or `street`, `city`, `state`.")
    return parts


def _skip_out(d: dict) -> dict:
    """One lookup in the API's own shape."""
    r = d.get("result") or {}
    c = r.get("contact") or {}
    return {
        "id": d["id"], "status": d["status"], "found": d.get("found"),
        "address": d.get("address"),
        "owner": {"name": c.get("full_name") or d.get("owner_name") or None,
                  "first_name": c.get("first_name") or None, "last_name": c.get("last_name") or None,
                  "mailing_address": c.get("mailing")} if (c or d.get("owner_name")) else None,
        "phones": [{"number": p["number"], "type": p["type"], "dnc": p["dnc"]} for p in r.get("phones") or []],
        "emails": r.get("emails") or [],
        "error": d.get("error"), "created_at": d.get("created_at"),
    }


def _balance(usage: dict | None) -> dict | None:
    if not usage:
        return None
    return {k: usage.get(k) for k in ("credits", "unlimited", "free_remaining", "balance_cents", "price_cents")}


def _refused(resp):
    import json

    body = json.loads(resp.body or b"{}")
    body.pop("usage", None)
    raise HTTPException(status_code=resp.status_code, detail=body.get("detail") or "Lookup refused",
                        headers={"Retry-After": resp.headers["retry-after"]} if "retry-after" in resp.headers else None)


@router.post("/skip-trace")
async def skip_trace(body: SkipTraceRequest, org: ApiOrgDep, db: DbDep):
    """Find a property's owner: name, mailing address, phones (mobile/landline, DNC flag) and emails.

    A match uses one lookup (free daily lookups first, then prepaid credits, then the lookup balance at
    `max_price_cents` or less); no match is free. An address looked up before comes back free."""
    from fastapi.responses import JSONResponse

    from app.routers.lead_finder import LookupRequest, create_lookup

    out = await create_lookup(LookupRequest(**_addr_fields(body), expected_price_cents=body.max_price_cents),
                              await _owner_ctx(db, org), db)
    if isinstance(out, JSONResponse):
        _refused(out)
    return {**_skip_out(out["lookup"]), "cached": out.get("cached", False), "account": _balance(out.get("usage"))}


@router.get("/skip-trace/{lookup_id}")
async def get_skip_trace(lookup_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    """A lookup you already ran (free)."""
    from app.routers.lead_finder import get_lookup

    return _skip_out(await get_lookup(lookup_id, await _owner_ctx(db, org), db))


@router.post("/skip-trace/batch", status_code=202)
async def skip_trace_batch(body: SkipTraceBatch, background: BackgroundTasks, org: ApiOrgDep, db: DbDep):
    """Look up many addresses (up to the Lead Finder file limit). Runs in the background: poll
    GET /api/v1/skip-trace/batch/{id} for progress and results."""
    import csv
    import io

    from fastapi.responses import JSONResponse

    from app.routers.lead_finder import BatchStart, BatchUpload, start_batch, upload_batch

    if not body.addresses:
        raise HTTPException(status_code=400, detail="Send at least one address in `addresses`.")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Address", "City", "State", "Zip"])
    for a in body.addresses:
        if a.address.strip() and not a.street.strip():
            from app.services import lead_finder as lf

            p = lf.parse_full_address(a.address.strip()[:400])
            w.writerow([p.get("street") or "", p.get("city") or "", p.get("state") or "", p.get("zip") or ""])
        else:
            w.writerow([a.street, a.city, a.state, a.zip])
    ctx = await _owner_ctx(db, org)
    draft = await upload_batch(BatchUpload(filename="api-batch.csv", text=buf.getvalue()), ctx, db)
    started = await start_batch(uuid.UUID(draft["id"]), background, ctx, db,
                                BatchStart(expected_price_cents=body.max_price_cents))
    if isinstance(started, JSONResponse):
        _refused(started)
    return {"id": draft["id"], "status": started.get("status"), "addresses": draft["valid"],
            "invalid": draft["invalid"], "already_looked_up": draft["cached_rows"]}


@router.get("/skip-trace/batch/{batch_id}")
async def get_skip_trace_batch(batch_id: uuid.UUID, org: ApiOrgDep, db: DbDep, offset: int = 0, limit: int = 100):
    """Progress and results of a batch (results page by `offset`/`limit`, up to 200)."""
    from app.models.lead_finder import PropertyLookup
    from app.routers.lead_finder import _check_stale, _get_batch, _row_count, batch_to_dict, lookup_to_dict

    ctx = await _owner_ctx(db, org)
    b = await _get_batch(db, ctx, batch_id)
    await _check_stale(db, ctx, b)
    rows = (await db.execute(select(PropertyLookup).where(PropertyLookup.batch_id == b.id)
                             .order_by(PropertyLookup.row_number).offset(max(0, offset))
                             .limit(max(1, min(limit, 200))))).scalars().all()
    d = batch_to_dict(b, await _row_count(db, b))
    return {"id": d["id"], "status": d["status"], "addresses": d["valid"], "processed": d["processed"],
            "found": d["matched"], "not_found": d["no_match"], "failed": d["failed"], "invalid": d["invalid"],
            "charged_cents": d["charged_cents"], "lookups_used": d["credits_used"],
            "finished_at": d["finished_at"], "results": [_skip_out(lookup_to_dict(r, full=True)) for r in rows]}
