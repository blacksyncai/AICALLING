"""
Public API v1 — for Zapier, Make, n8n or your own code. Authenticate with an
account API key: `Authorization: Bearer bsk_…` (create one under Integrations).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select

from app.services.billing.credits import exact, exact_balance_milli
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.routers.calls import call_to_dict
from app.routers.campaigns import CampaignCreate, create_campaign
from app.routers.contacts import ContactPatch, _clean_tags, _merge_variables, apply_patch, contact_to_dict, remove_contact
from app.services.accounts import InsufficientCredits, emit_event
from app.services.auth import ApiOrgDep, DbDep
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/v1", tags=["public api"])


class ContactCreate(BaseModel):
    from_number: str | None = None
    ghl_contact_id: str = ""
    name: str = ""
    phone: str
    email: str = ""
    company: str = ""
    role: str = ""
    notes: str = ""
    tags: list[str] = []
    campaign_id: uuid.UUID | None = None
    # Custom call variables, usable as {{name}} in the agent's script. "custom_fields" is accepted too.
    variables: dict[str, str | int | float | bool | None] | None = None
    custom_fields: dict[str, str | int | float | bool | None] | None = None
    # A contact with this phone number already in the account is updated instead of duplicated.
    # Send false to always create a new contact (the old behaviour).
    upsert: bool = True
    # Optional: have this agent call the contact right away.
    call_with_agent_id: uuid.UUID | None = None


class ContactUpdate(ContactPatch):
    """PATCH body: send only what changes. `variables` merge into the current ones; an empty value removes one."""
    variables: dict[str, str | int | float | bool | None] | None = None


def _vars(*maps) -> dict | None:
    merged: dict = {}
    for m in maps:
        for k, v in (m or {}).items():
            merged[k] = "" if v is None else str(v)
    return merged or None


async def _api_contact(db, org, contact_id: uuid.UUID) -> Lead:
    lead = await db.get(Lead, contact_id)
    if not lead or lead.org_id != org.id:
        raise HTTPException(status_code=404, detail="Contact not found")
    return lead


class CallCreate(BaseModel):
    from_number: str | None = None
    ghl_contact_id: str = ""
    variables: dict[str, str | int | float | bool | None] | None = None
    name: str = ""
    email: str = ""
    company: str = ""
    agent_id: uuid.UUID
    phone: str | None = None
    to_phone: str | None = None
    contact_id: uuid.UUID | None = None


async def _agent(db, org, agent_id: uuid.UUID) -> Agent:
    agent = await db.get(Agent, agent_id)
    if not agent or agent.org_id != org.id:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _place_call(db, org, agent: Agent, lead: Lead | None, to_phone: str | None, *, from_number=None, variables=None) -> CallLog:
    from app.services.outbound_call import CallSetupError, call_service

    try:
        return await call_service.dispatch_call(lead, db, agent=agent, to_phone=to_phone,
                                                from_number=from_number, variables=variables)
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


@router.post("/campaigns", status_code=201)
async def create_outbound_campaign(body: CampaignCreate, org: ApiOrgDep, db: DbDep):
    if body.direction != "outbound":
        raise HTTPException(400, "Use the inbound campaign setup to enable answering.")
    return await create_campaign(body, SimpleNamespace(org=org), db)


@router.get("/campaigns")
async def list_campaigns(org: ApiOrgDep, db: DbDep):
    rows = (await db.execute(select(Campaign).where(Campaign.org_id == org.id)
                             .order_by(Campaign.created_at.desc()))).scalars()
    return {"campaigns": [{"id": str(c.id), "name": c.name, "status": c.status,
                           "caller_number_pool": c.caller_number_pool or [],
                           "number_rotation_enabled": bool(c.number_rotation_enabled),
                           "local_presence": bool(c.local_presence)} for c in rows]}


def _cursor_encode(lead: Lead) -> str:
    import base64

    return base64.urlsafe_b64encode(f"{lead.created_at.isoformat()}|{lead.id}".encode()).decode().rstrip("=")


def _cursor_decode(cursor: str):
    import base64
    from datetime import datetime

    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, cid = raw.split("|", 1)
        return datetime.fromisoformat(ts), uuid.UUID(cid)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid cursor. Use next_cursor from the previous page.")


@router.get("/contacts")
async def list_contacts(request: Request, org: ApiOrgDep, db: DbDep, phone: str | None = None,
                        limit: int = Query(default=50, ge=1, le=500), offset: int = Query(default=0, ge=0),
                        cursor: str | None = None):
    """Contacts, newest first. Page with `cursor` (next_cursor from the last page; stable while contacts
    are added) or `offset`. `total` counts every match."""
    from sqlalchemy import and_, func, or_

    base = select(Lead).where(Lead.org_id == org.id)
    if phone:
        base = base.where(Lead.phone == normalize_phone(phone))
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    stmt = base
    if cursor:
        ts, cid = _cursor_decode(cursor)
        if ts.tzinfo is None:
            from datetime import timezone

            ts = ts.replace(tzinfo=timezone.utc)
        stmt = stmt.where(or_(Lead.created_at < ts, and_(Lead.created_at == ts, Lead.id < cid)))
    elif offset:
        stmt = stmt.offset(offset)
    rows = (await db.execute(stmt.order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit + 1))).scalars().all()
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = _cursor_encode(rows[-1]) if more and rows else None
    next_url = None
    if next_cursor:
        params = {"limit": str(limit), "cursor": next_cursor, **({"phone": phone} if phone else {})}
        u = request.url.replace_query_params(**params)
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        next_url = str(u.replace(scheme=proto) if proto in ("http", "https") else u)
    return {"contacts": [contact_to_dict(l) for l in rows], "total": total, "limit": limit,
            "offset": None if cursor else offset, "has_more": more, "next_cursor": next_cursor, "next": next_url}


@router.post("/contacts", status_code=201)
async def create_contact(body: ContactCreate, org: ApiOrgDep, db: DbDep, response: Response):
    """Add a contact (e.g. a new form fill), optionally to a campaign, optionally calling them now.

    Upserts by phone within the account: if the number is already a contact, that contact is updated
    (non-empty fields replace, tags and variables merge) and the response is 200 with "created": false.
    """
    phone = normalize_phone(body.phone)
    if len(phone) < 11:
        raise HTTPException(status_code=400, detail="Enter a valid phone number, e.g. +14155550123.")
    campaign = None
    if body.campaign_id:
        campaign = await db.get(Campaign, body.campaign_id)
        if not campaign or campaign.org_id != org.id:
            raise HTTPException(status_code=404, detail="Campaign not found")
    agent = await _agent(db, org, body.call_with_agent_id) if body.call_with_agent_id else None
    variables = _vars(body.custom_fields, body.variables)
    existing = None
    if body.upsert:
        existing = (await db.execute(select(Lead).where(Lead.org_id == org.id, Lead.phone == phone)
                                     .order_by(Lead.created_at).limit(1))).scalars().first()
    if existing:
        changes: dict = {k: v.strip() for k, v in {"name": body.name, "email": body.email, "company": body.company,
                                                      "role": body.role, "notes": body.notes}.items() if v and v.strip()}
        if body.tags:
            changes["tags"] = _clean_tags([*(existing.tags or []), *body.tags])
        if variables:
            changes["custom_fields"] = variables
        if campaign:
            changes["campaign_id"] = campaign.id
        lead = existing
        data = await apply_patch(db, SimpleNamespace(org=org), lead, changes)
        data["created"] = False
        response.status_code = 200
    else:
        lead = Lead(
            id=uuid.uuid4(), org_id=org.id, name=body.name.strip() or phone, phone=phone, email=body.email.strip(),
            company=body.company.strip(), role=body.role.strip(), notes=body.notes.strip() or None,
            tags=_clean_tags(body.tags) or None, custom_fields=_merge_variables(None, variables),
            campaign_id=campaign.id if campaign else None, intent_source="api", status="new",
        )
        db.add(lead)
        if campaign:
            campaign.total_targets = (campaign.total_targets or 0) + 1
        await db.commit()
        data = contact_to_dict(lead, campaign.name if campaign else None)
        data["created"] = True
        await emit_event(org.id, "contact.created", data)
    if body.ghl_contact_id:
        lead.crm_refs = {**(lead.crm_refs or {}), "highlevel": body.ghl_contact_id}
        await db.commit()
    if agent:
        call = await _place_call(db, org, agent, lead, None, from_number=body.from_number, variables=variables)
        data["call_id"] = str(call.id)
    return data


@router.get("/contacts/{contact_id}")
async def get_contact(contact_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    lead = await _api_contact(db, org, contact_id)
    campaign = await db.get(Campaign, lead.campaign_id) if lead.campaign_id else None
    return contact_to_dict(lead, campaign.name if campaign else None)


@router.patch("/contacts/{contact_id}")
async def update_contact(contact_id: uuid.UUID, body: ContactUpdate, org: ApiOrgDep, db: DbDep):
    """Change a contact: send only the fields that change. Variables merge; an empty value removes one."""
    lead = await _api_contact(db, org, contact_id)
    data = body.model_dump(exclude_unset=True)
    extra = data.pop("variables", None)
    if extra is not None or "custom_fields" in data:
        data["custom_fields"] = _vars(data.get("custom_fields"), extra) or {}
    return await apply_patch(db, SimpleNamespace(org=org), lead, data)


@router.delete("/contacts/{contact_id}", status_code=204)
async def delete_contact(contact_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    """Remove a contact. Its past calls stay in call history."""
    await remove_contact(db, await _api_contact(db, org, contact_id))


@router.post("/calls", status_code=201)
async def create_call(body: CallCreate, org: ApiOrgDep, db: DbDep):
    """Have an agent call a contact (contact_id) or any number (to_phone) now."""
    agent = await _agent(db, org, body.agent_id)
    body.to_phone = body.to_phone or body.phone
    lead = None
    if body.contact_id:
        lead = await db.get(Lead, body.contact_id)
        if not lead or lead.org_id != org.id:
            raise HTTPException(status_code=404, detail="Contact not found")
    elif not body.to_phone:
        raise HTTPException(status_code=400, detail="Send contact_id or to_phone.")
    elif body.ghl_contact_id or body.name or body.email or body.company:
        data = await create_contact(ContactCreate(phone=body.to_phone, name=body.name, email=body.email,
            company=body.company, variables=body.variables, ghl_contact_id=body.ghl_contact_id), org, db, Response())
        lead = await _api_contact(db, org, uuid.UUID(data["id"]))
    if lead and body.ghl_contact_id and (lead.crm_refs or {}).get("highlevel") != body.ghl_contact_id:
        lead.crm_refs = {**(lead.crm_refs or {}), "highlevel": body.ghl_contact_id}
        await db.commit()
    call = await _place_call(db, org, agent, lead, body.to_phone, from_number=body.from_number, variables=body.variables)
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


_REFUSAL_FIELDS = ("code", "price_cents", "count", "total_cents", "balance_cents", "free_daily", "needed", "available")


def _refused(resp):
    """A refused lookup as the API's error: the message plus what's needed to act on it (e.g. the price)."""
    import json

    from fastapi.responses import JSONResponse

    body = json.loads(resp.body or b"{}")
    out = {"detail": body.get("detail") or "Lookup refused", **{k: body[k] for k in _REFUSAL_FIELDS if k in body}}
    return JSONResponse(status_code=resp.status_code, content=out,
                        headers={"Retry-After": resp.headers["retry-after"]} if "retry-after" in resp.headers else None)


async def _accepted_price(db, org, max_price_cents: int | None) -> int | None:
    """`max_price_cents` is a ceiling: when today's per-lookup price is at or under it, that price is accepted."""
    if max_price_cents is None:
        return None
    from app.services.billing import lookups

    price = (await lookups.status(db, org)).get("price_cents")
    return price if price is not None and price <= max_price_cents else max_price_cents


@router.post("/skip-trace")
async def skip_trace(body: SkipTraceRequest, org: ApiOrgDep, db: DbDep):
    """Find a property's owner: name, mailing address, phones (mobile/landline, DNC flag) and emails.

    A match uses one lookup (free daily lookups first, then prepaid credits, then the lookup balance at
    `max_price_cents` or less); no match is free. Without an accepted price, a paid lookup answers 402 with
    code "confirm_price" and price_cents, and nothing is charged. An address looked up before comes back free."""
    from fastapi.responses import JSONResponse

    from app.routers.lead_finder import LookupRequest, create_lookup

    out = await create_lookup(LookupRequest(**_addr_fields(body),
                                            expected_price_cents=await _accepted_price(db, org, body.max_price_cents)),
                              await _owner_ctx(db, org), db)
    if isinstance(out, JSONResponse):
        return _refused(out)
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
                                BatchStart(expected_price_cents=await _accepted_price(db, org, body.max_price_cents)))
    if isinstance(started, JSONResponse):
        return _refused(started)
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


# ── Call triggers (GoHighLevel workflows, external AI agents) ─────────────────


from fastapi import Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402


@router.post("/triggers")
async def create_trigger(request: Request, org: ApiOrgDep, db: DbDep):
    """Ask an agent to call someone for an event (new_lead, callback_request, appointment_confirmation,
    appointment_reminder, no_show, reactivation, tag_added, stage_changed). Accepts our documented body or a
    GoHighLevel workflow webhook. Idempotent: the same idempotency_key (or the same event, contact and
    appointment on the same day) never calls twice."""
    from app.services import call_triggers

    try:
        raw = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_payload", "message": "Send a JSON body."}, status_code=400)
    source = "ghl" if isinstance(raw, dict) and (raw.get("location") or raw.get("customData") or raw.get("contact_id")) else "api"
    try:
        status, body = await call_triggers.submit(db, org, raw, source=source)
    except call_triggers.TriggerError as exc:
        await db.rollback()
        return JSONResponse(exc.body(), status_code=exc.status)
    return JSONResponse(body, status_code=status)


@router.get("/triggers")
async def list_triggers(org: ApiOrgDep, db: DbDep, limit: int = Query(default=25, ge=1, le=100)):
    from app.models.crm import CallTrigger
    from app.services.call_triggers import to_dict

    rows = (await db.execute(select(CallTrigger).where(CallTrigger.org_id == org.id)
                             .order_by(CallTrigger.created_at.desc()).limit(limit))).scalars().all()
    return {"triggers": [to_dict(r) for r in rows]}


async def _trigger(db, org, trigger_id: uuid.UUID):
    from app.models.crm import CallTrigger

    row = await db.get(CallTrigger, trigger_id)
    if not row or row.org_id != org.id:
        raise HTTPException(status_code=404, detail="Trigger not found")
    return row


@router.get("/triggers/{trigger_id}")
async def get_trigger(trigger_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    from app.services.call_triggers import to_dict

    return to_dict(await _trigger(db, org, trigger_id))


@router.delete("/triggers/{trigger_id}")
async def cancel_trigger(trigger_id: uuid.UUID, org: ApiOrgDep, db: DbDep):
    """Cancel a trigger that hasn't called yet (e.g. a scheduled callback)."""
    from app.services.call_triggers import to_dict

    row = await _trigger(db, org, trigger_id)
    if row.status != "scheduled":
        raise HTTPException(status_code=409, detail=f"Already {row.status}; only scheduled triggers can be cancelled.")
    row.status = "cancelled"
    await db.commit()
    return to_dict(row)


# ── Calendar: availability and appointments, on the agent's own calendar ──────


class AppointmentIn(BaseModel):
    agent_id: uuid.UUID
    start: str
    name: str = ""
    phone: str = ""
    email: str = ""


class AppointmentChange(BaseModel):
    agent_id: uuid.UUID
    start: str | None = None
    status: str | None = None  # confirmed | cancelled


def _calendar_http_error(exc: Exception) -> HTTPException:
    from app.services.calendar import BookingRejected

    if isinstance(exc, BookingRejected):
        code = "slot_unavailable" if exc.slot_taken else "rejected"
        return HTTPException(status_code=409 if exc.slot_taken else 422, detail={"error": code, "message": exc.reason})
    return HTTPException(status_code=503, detail={"error": "calendar_unavailable", "message": str(exc)
                                                  or "The calendar didn't answer. Nothing is confirmed; don't retry blindly."})


async def _cal_agent(db, org, agent_id: uuid.UUID):
    agent = await _agent(db, org, agent_id)
    if not agent.calcom_event_type_id:
        raise HTTPException(status_code=400, detail={"error": "no_calendar", "message": "This agent has no calendar connected."})
    return agent


@router.get("/agents/{agent_id}/availability")
async def availability(agent_id: uuid.UUID, org: ApiOrgDep, db: DbDep, date: str = "", time_of_day: str = "",
                       count: int = Query(default=5, ge=1, le=20)):
    """Open times on the agent's calendar (GoHighLevel, Cal.com or Calendly), from `date` (YYYY-MM-DD)."""
    from app.services import calendar as cal
    from app.services import ghl_calendar as ghl
    from app.services.secret_store import decrypt_value

    agent = await _cal_agent(db, org, agent_id)
    try:
        if agent.calendar_provider == "ghl":
            conn, cal_id, tz, user = await ghl.for_agent(db, agent)
            slots = await ghl.fetch_slots(conn, cal_id, date, tz, time_of_day=time_of_day, count=count, user_id=user)
        else:
            tz = agent.calendar_timezone
            slots = await cal.fetch_slots(date, agent.calcom_event_type_id, decrypt_value(agent.calcom_api_key_enc), tz,
                                          time_of_day=time_of_day, count=count, provider=agent.calendar_provider)
    except cal.CalendarUnavailable as exc:
        raise _calendar_http_error(exc) from exc
    return {"timezone": tz or "UTC", "slots": slots}


@router.get("/appointments")
async def find_appointments(org: ApiOrgDep, db: DbDep, agent_id: uuid.UUID, phone: str = "", email: str = "",
                            ghl_contact_id: str = ""):
    """A person's upcoming appointments on the agent's calendar (GoHighLevel: by contact id, phone or email;
    Cal.com: by email)."""
    from app.services import calendar as cal
    from app.services import ghl_calendar as ghl
    from app.services.secret_store import decrypt_value

    agent = await _cal_agent(db, org, agent_id)
    try:
        if agent.calendar_provider == "ghl":
            conn, _, tz, _ = await ghl.for_agent(db, agent)
            cid = await ghl.find_contact(conn, contact_id=ghl_contact_id, phone=normalize_phone(phone) if phone else "",
                                         email=email)
            rows = await ghl.contact_appointments(conn, cid, tz) if cid else []
        else:
            rows = await cal.find_bookings(decrypt_value(agent.calcom_api_key_enc), email=email, tz=agent.calendar_timezone)
    except cal.CalendarUnavailable as exc:
        raise _calendar_http_error(exc) from exc
    return {"appointments": rows}


@router.post("/appointments", status_code=201)
async def book_appointment(body: AppointmentIn, org: ApiOrgDep, db: DbDep):
    """Book an open time (from /availability). The time is re-checked first; a duplicate for the same person and
    time returns the existing appointment (duplicate: true)."""
    from app.services import calendar as cal
    from app.services import ghl_calendar as ghl
    from app.services.secret_store import decrypt_value

    agent = await _cal_agent(db, org, body.agent_id)
    try:
        if agent.calendar_provider == "ghl":
            conn, cal_id, tz, user = await ghl.for_agent(db, agent)
            return await ghl.book(conn, cal_id, body.start, name=body.name, phone=normalize_phone(body.phone) if body.phone else "",
                                  email=body.email, tz=tz, user_id=user)
        link = await cal.create_booking(body.start, body.email, body.name, agent.calcom_event_type_id,
                                        decrypt_value(agent.calcom_api_key_enc), agent.calendar_timezone,
                                        provider=agent.calendar_provider, phone=body.phone)
        return {"receipt": link, "start": body.start, "duplicate": False}
    except cal.CalendarUnavailable as exc:
        raise _calendar_http_error(exc) from exc


@router.patch("/appointments/{appointment_id}")
async def change_appointment(appointment_id: str, body: AppointmentChange, org: ApiOrgDep, db: DbDep):
    """Reschedule (start) or confirm / cancel (status) an appointment on the agent's calendar."""
    from app.services import calendar as cal
    from app.services import ghl_calendar as ghl
    from app.services.secret_store import decrypt_value

    agent = await _cal_agent(db, org, body.agent_id)
    if not body.start and body.status not in ("confirmed", "cancelled"):
        raise HTTPException(status_code=400, detail={"error": "invalid_payload", "message": "Send start, or status confirmed/cancelled."})
    try:
        if agent.calendar_provider == "ghl":
            conn, cal_id, tz, _ = await ghl.for_agent(db, agent)
            if body.start:
                return await ghl.reschedule(conn, appointment_id, body.start, tz=tz)
            await ghl.set_status(conn, appointment_id, body.status)
            return {"id": appointment_id, "status": body.status}
        key = decrypt_value(agent.calcom_api_key_enc)
        if body.start:
            return {"receipt": await cal.reschedule_booking(key, appointment_id, body.start), "start": body.start}
        if body.status == "cancelled":
            await cal.cancel_booking(key, appointment_id)
            return {"id": appointment_id, "status": "cancelled"}
        raise HTTPException(status_code=400, detail={"error": "unsupported", "message": "Cal.com bookings are confirmed when made."})
    except cal.CalendarUnavailable as exc:
        raise _calendar_http_error(exc) from exc
