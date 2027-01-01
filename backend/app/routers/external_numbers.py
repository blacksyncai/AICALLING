import uuid
from datetime import datetime, timedelta, timezone

import phonenumbers
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from twilio.request_validator import RequestValidator

from app.config import settings
from app.models.agent import Agent
from app.models.billing import ExternalNumber as Number
from app.services import external_numbers as lc, secret_store, telephony
from app.services.auth import DbDep, ManagerDep
from app.services.crm.http import CrmError

router = APIRouter(prefix="/api/lc-numbers", tags=["LC Phone"])


class Add(BaseModel):
    numbers: list[str] = Field(default_factory=list, max_length=100)
    label: str = Field(default="", max_length=100)
    inventory: bool = False


class Queue(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class Forward(BaseModel):
    destination: str | None = None


async def connected(db, org):
    conn = await lc.connection(db, org)
    if not conn or not (conn.config or {}).get("location_id"):
        raise HTTPException(409, "Connect a HighLevel location first.")
    if not (lc.enabled(org) or lc.opted_in(conn)):
        raise HTTPException(409, "Turn your own numbers on first.")
    return conn


async def destinations(db, org):
    agents = {a.id: a.name for a in await db.scalars(select(Agent).filter_by(org_id=org))}
    return {n.number: agents[n.inbound_agent_id] for n in await telephony.active_numbers(db, org)
            if n.inbound_agent_id in agents}


@router.get("")
async def listing(ctx: ManagerDep, db: DbDep):
    org = ctx.org.id
    conn = await lc.location(db, org)
    if not conn:
        return {"enabled": False, "connected": False, "ready": lc.ready()}
    location = conn.config["location_id"]
    if not (lc.enabled(org) or lc.opted_in(conn)):
        return {"enabled": False, "connected": True, "ready": lc.ready(), "location": location}
    targets = await destinations(db, org)
    rows = await db.scalars(select(Number).where(*lc.scope(conn)).order_by(Number.number))
    return {"enabled": True, "connected": True, "ready": lc.ready(), "location": location, "targets": targets,
            "numbers": [{"id": r.id, "number": r.number, "label": r.label, "status": r.status,
                         "error": r.error, "destination": r.destination if r.destination in targets else None,
                         "code": secret_store.decrypt_value(r.code_enc) if r.status == "calling" else None}
                        for r in rows]}


@router.post("/enable")
async def enable(ctx: ManagerDep, db: DbDep):
    """An account turns on its own numbers: import, verify and call from its LC Phone lines."""
    conn = await lc.location(db, ctx.org.id)
    if not conn:
        raise HTTPException(409, "Connect a HighLevel location first.")
    lc.set_opted_in(conn, True, ctx.user.id)
    await db.commit()
    return {"enabled": True}


@router.delete("/enable")
async def disable(ctx: ManagerDep, db: DbDep):
    org = ctx.org.id
    conn = await lc.connection(db, org)
    if not conn:
        return {"enabled": False}
    if lc.enabled(org):
        raise HTTPException(409, "BlackSync support manages your own numbers. Ask them to turn this off.")
    rows = list(await db.scalars(select(Number).where(*lc.scope(conn))))
    lc.set_opted_in(conn, False, ctx.user.id)
    await db.execute(update(Agent).where(Agent.org_id == org,
                                         Agent.caller_number.in_([r.number for r in rows])).values(caller_number=None))
    await db.execute(update(Number).where(*lc.scope(conn), Number.status.in_(("queued", "calling", "requesting")))
                     .values(status="pending", code_enc=None, attempt=None, call_sid=None,
                             requested_at=None, error=""))
    await db.commit()
    for number in [r.number for r in rows if r.status == "active"]:
        await lc.retract(number)
    return {"enabled": False}


@router.post("")
async def add(body: Add, ctx: ManagerDep, db: DbDep):
    conn = await connected(db, ctx.org.id)
    try:
        entries = await lc.inventory(conn) if body.inventory else dict.fromkeys(body.numbers, body.label)
    except (CrmError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(422, "Check LC Phone and phonenumbers.read, or paste your LC numbers.") from exc
    if not entries:
        raise HTTPException(422, "No voice numbers found.")
    existing = set(await db.scalars(select(Number.number).filter_by(org_id=ctx.org.id)))
    added, invalid = [], []
    for raw, label in entries.items():
        try:
            parsed = phonenumbers.parse(raw, "US")
            if parsed.extension or not phonenumbers.is_valid_number(parsed):
                raise ValueError()
            number = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        except (phonenumbers.NumberParseException, ValueError):
            invalid.append(raw)
            continue
        if number not in existing:
            db.add(Number(org_id=ctx.org.id, connection_id=conn.id, location=conn.config["location_id"],
                          number=number, label=label[:100], source="lc_import" if body.inventory else "lc_manual"))
            added.append(number)
            existing.add(number)
    await db.commit()
    return {"added": len(added), "invalid": invalid}


@router.post("/verify")
async def verify(body: Queue, ctx: ManagerDep, db: DbDep):
    conn = await connected(db, ctx.org.id)
    if not lc.ready():
        raise HTTPException(409, "Carrier verification is not configured.")
    result = await db.execute(update(Number).where(*lc.scope(conn), Number.id.in_(body.ids),
        Number.status.in_(["pending", "failed"])).values(status="queued", error=""))
    await db.commit()
    return {"queued": result.rowcount}


@router.post("/result/{attempt}")
async def result(attempt: uuid.UUID, request: Request, db: DbDep):
    form = await request.form()
    if not settings.twilio_ready or not RequestValidator(settings.twilio_auth_token).validate(
            lc.callback(attempt), form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403)
    row = await db.scalar(select(Number).filter_by(attempt=attempt, status="calling").with_for_update())
    if not row or row.call_sid != form.get("CallSid") or row.account_sid != form.get("AccountSid"):
        return {"accepted": False}
    requested = row.requested_at.replace(tzinfo=timezone.utc) if row.requested_at else None
    activated = False
    if not requested or datetime.now(timezone.utc) - requested > timedelta(minutes=10):
        lc.fail(row, "Verification expired. Retry when ready.")
    elif form.get("VerificationStatus") == "success" and form.get("OutgoingCallerIdSid"):
        row.status, row.verified_at = "active", datetime.now(timezone.utc)
        row.caller_sid, row.code_enc = form["OutgoingCallerIdSid"], None
        activated = True
    else:
        lc.fail(row, "Carrier verification failed. Answer the next call and enter its new code.")
    number = row.number
    await db.commit()
    if activated:
        await lc.publish(number)
    return {"accepted": True}


async def owned(db, org, key):
    conn = await lc.location(db, org)
    if not conn:
        raise HTTPException(409, "Connect a HighLevel location first.")
    row = await db.scalar(select(Number).where(*lc.scope(conn), Number.id == key).with_for_update())
    if not row:
        raise HTTPException(404)
    return row


@router.patch("/{key}")
async def forward(key: uuid.UUID, body: Forward, ctx: ManagerDep, db: DbDep):
    row = await owned(db, ctx.org.id, key)
    if body.destination is not None and body.destination not in await destinations(db, ctx.org.id):
        raise HTTPException(400, "Select an active inbound campaign number.")
    row.destination = body.destination
    await db.commit()
    return {"saved": True}


@router.delete("/{key}")
async def remove(key: uuid.UUID, ctx: ManagerDep, db: DbDep):
    row = await owned(db, ctx.org.id, key)
    number, published = row.number, row.status == "active"
    await db.execute(update(Agent).filter_by(org_id=ctx.org.id, caller_number=row.number).values(caller_number=None))
    await db.delete(row)
    await db.commit()
    if published:
        await lc.retract(number)
    return {"removed": True}
