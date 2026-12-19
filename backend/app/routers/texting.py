"""Texting automations, blasts and the message log, on top of the account's Twilio / Telnyx connection."""

from __future__ import annotations

import uuid
from typing import Literal

import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import settings
from app.models.agent import Agent
from app.models.lead import Lead
from app.models.messaging import TextAutomation, TextBlast, TextMessage
from app.services import texting
from app.services.auth import CtxDep, DbDep, ManagerDep

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/texting", tags=["texting"])


class Step(BaseModel):
    delay_minutes: int = Field(default=0, ge=0, le=60 * 24 * 60)
    body: str = Field(default="", max_length=texting.MAX_BODY)


class AutomationIn(BaseModel):
    name: str = Field(default="", max_length=120)
    agent_id: str | None = None
    trigger: Literal["during_call", "after_call", "no_answer"]
    outcomes: list[str] = Field(default_factory=list)
    when: str = Field(default="", max_length=1000)
    steps: list[Step] = Field(default_factory=list, max_length=10)
    once_per_contact: bool = True
    stop_on_reply: bool = True
    enabled: bool = True


class AutomationPatch(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    agent_id: str | None = None
    clear_agent: bool = False
    outcomes: list[str] | None = None
    when: str | None = Field(default=None, max_length=1000)
    steps: list[Step] | None = Field(default=None, max_length=10)
    once_per_contact: bool | None = None
    stop_on_reply: bool | None = None
    enabled: bool | None = None


class BlastIn(BaseModel):
    name: str = Field(default="", max_length=120)
    body: str = Field(min_length=1, max_length=texting.MAX_BODY)
    campaign_id: str | None = None
    tag: str | None = Field(default=None, max_length=80)
    add_opt_out: bool = True
    confirm: bool = False  # False: only count who'd get it


def _auto_dict(a: TextAutomation, agents: dict) -> dict:
    return {"id": str(a.id), "name": a.name, "agent_id": str(a.agent_id) if a.agent_id else None,
            "agent_name": agents.get(a.agent_id, "") if a.agent_id else "", "trigger": a.trigger,
            "outcomes": a.outcomes or [], "when": a.when, "steps": a.steps or [], "once_per_contact": a.once_per_contact,
            "stop_on_reply": a.stop_on_reply, "enabled": a.enabled,
            "placeholders": sorted({p for s in a.steps or [] for p in texting.placeholders((s or {}).get("body", ""))})}


async def _agent_names(db, org_id) -> dict:
    return {a.id: a.name for a in (await db.execute(select(Agent).where(Agent.org_id == org_id))).scalars().all()}


async def _check_agent(db, org_id, agent_id: str | None):
    if not agent_id:
        return None
    try:
        aid = uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Unknown agent.")
    agent = await db.get(Agent, aid)
    if agent is None or agent.org_id != org_id:
        raise HTTPException(status_code=404, detail="Agent not found.")
    return aid


def _clean_steps(steps: list[Step], trigger: str) -> list[dict]:
    out = [{"delay_minutes": s.delay_minutes, "body": s.body.strip()} for s in steps if s.body.strip()]
    if not out:
        raise HTTPException(status_code=422, detail="Write the text to send.")
    if trigger == "during_call":
        out[0]["delay_minutes"] = 0
    return out


def inbound_url(token: str) -> str:
    base = (settings.app_url or "https://blacksync.si").rstrip("/")  # the provider needs a full URL
    return f"{base}/api/texting/inbound/{token}"


@router.get("")
async def overview(ctx: CtxDep, db: DbDep):
    conn = await texting.connection(db, ctx.org.id)
    agents = await _agent_names(db, ctx.org.id)
    autos = (await db.execute(select(TextAutomation).where(TextAutomation.org_id == ctx.org.id)
                              .order_by(TextAutomation.created_at))).scalars().all()
    blasts = (await db.execute(select(TextBlast).where(TextBlast.org_id == ctx.org.id)
                               .order_by(TextBlast.created_at.desc()).limit(10))).scalars().all()
    counts = {}
    if blasts:
        for bid, status, n in (await db.execute(select(TextMessage.blast_id, TextMessage.status, func.count()).where(
                TextMessage.blast_id.in_([b.id for b in blasts])).group_by(TextMessage.blast_id, TextMessage.status))).all():
            counts.setdefault(bid, {})[status] = n
    if conn is not None and not conn.inbound_token:
        texting.ensure_token(conn)
        await db.commit()
    return {
        "connected": conn is not None,
        "provider": conn.provider if conn else None,
        "from_number": conn.from_number if conn else None,
        "reply_url": inbound_url(conn.inbound_token) if conn else None,
        "automations": [_auto_dict(a, agents) for a in autos],
        "blasts": [{"id": str(b.id), "name": b.name, "body": b.body, "status": b.status, "total": b.total,
                    "counts": counts.get(b.id, {}), "created_at": b.created_at.isoformat()} for b in blasts],
        "agents": [{"id": str(k), "name": v} for k, v in agents.items()],
        "unread": (await db.execute(select(func.count()).select_from(TextMessage).where(
            TextMessage.org_id == ctx.org.id, TextMessage.direction == "in", TextMessage.seen_at.is_(None)))).scalar() or 0,
        "variables": ["first_name", "name", "agent_name", "business_name", "meeting_time", "meeting_link",
                      "property_street", "property_address", "company", "email"],
    }


@router.post("/automations", status_code=201)
async def create_automation(body: AutomationIn, ctx: ManagerDep, db: DbDep):
    agent_id = await _check_agent(db, ctx.org.id, body.agent_id)
    if body.trigger == "during_call" and not body.when.strip():
        raise HTTPException(status_code=422, detail="Say when the agent should send it (e.g. after booking).")
    a = TextAutomation(org_id=ctx.org.id, agent_id=agent_id, name=body.name.strip() or _default_name(body.trigger),
                       trigger=body.trigger, outcomes=[o for o in body.outcomes if o][:20], when=body.when.strip(),
                       steps=_clean_steps(body.steps, body.trigger), once_per_contact=body.once_per_contact,
                       stop_on_reply=body.stop_on_reply, enabled=body.enabled)
    db.add(a)
    await db.commit()
    return _auto_dict(a, await _agent_names(db, ctx.org.id))


def _default_name(trigger: str) -> str:
    return {"during_call": "Text during the call", "after_call": "Follow-up after the call",
            "no_answer": "Couldn't reach you"}[trigger]


async def _own(db, org_id, automation_id: uuid.UUID) -> TextAutomation:
    a = await db.get(TextAutomation, automation_id)
    if a is None or a.org_id != org_id:
        raise HTTPException(status_code=404, detail="Automation not found.")
    return a


@router.patch("/automations/{automation_id}")
async def update_automation(automation_id: uuid.UUID, body: AutomationPatch, ctx: ManagerDep, db: DbDep):
    a = await _own(db, ctx.org.id, automation_id)
    if body.clear_agent:
        a.agent_id = None
    elif body.agent_id is not None:
        a.agent_id = await _check_agent(db, ctx.org.id, body.agent_id)
    if body.name is not None:
        a.name = body.name.strip() or _default_name(a.trigger)
    if body.outcomes is not None:
        a.outcomes = [o for o in body.outcomes if o][:20]
    if body.when is not None:
        a.when = body.when.strip()
    if body.steps is not None:
        a.steps = _clean_steps(body.steps, a.trigger)
    for field in ("once_per_contact", "stop_on_reply", "enabled"):
        if getattr(body, field) is not None:
            setattr(a, field, getattr(body, field))
    if body.enabled is False:  # turning it off stops what it already queued
        for m in (await db.execute(select(TextMessage).where(TextMessage.automation_id == a.id,
                                                             TextMessage.status == "queued"))).scalars().all():
            m.status, m.error = "cancelled", "Automation turned off"
    await db.commit()
    return _auto_dict(a, await _agent_names(db, ctx.org.id))


@router.delete("/automations/{automation_id}", status_code=204)
async def delete_automation(automation_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    a = await _own(db, ctx.org.id, automation_id)
    for m in (await db.execute(select(TextMessage).where(TextMessage.automation_id == a.id,
                                                         TextMessage.status == "queued"))).scalars().all():
        m.status, m.error = "cancelled", "Automation deleted"
    await db.delete(a)
    await db.commit()
    return Response(status_code=204)


@router.get("/messages")
async def messages(ctx: CtxDep, db: DbDep, limit: int = 50, status: str | None = None):
    q = select(TextMessage).where(TextMessage.org_id == ctx.org.id)
    if status:
        q = q.where(TextMessage.status == status)
    rows = (await db.execute(q.order_by(TextMessage.created_at.desc()).limit(min(max(limit, 1), 200)))).scalars().all()
    leads = {}
    ids = {r.lead_id for r in rows if r.lead_id}
    if ids:
        leads = {l.id: l.name for l in (await db.execute(select(Lead).where(Lead.id.in_(ids)))).scalars().all()}
    autos = {a.id: a.name for a in (await db.execute(select(TextAutomation).where(
        TextAutomation.org_id == ctx.org.id))).scalars().all()}
    return {"messages": [{
        "id": str(r.id), "phone": r.phone, "contact_name": leads.get(r.lead_id, ""), "direction": r.direction,
        "body": r.body, "status": r.status, "error": r.error,
        "send_at": r.send_at.isoformat() if r.send_at else None, "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        "source": autos.get(r.automation_id, "") if r.automation_id else ("Text blast" if r.blast_id else ""),
        "lead_id": str(r.lead_id) if r.lead_id else None, "created_at": r.created_at.isoformat(),
    } for r in rows]}


@router.post("/messages/{message_id}/cancel")
async def cancel_message(message_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    m = await db.get(TextMessage, message_id)
    if m is None or m.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Text not found.")
    if m.status != "queued":
        raise HTTPException(status_code=409, detail="It isn't waiting to send anymore.")
    m.status, m.error = "cancelled", "Cancelled by you"
    await db.commit()
    return {"ok": True}


# ── Inbox: conversations, one per phone number ────────────────────────────────

class ReplyIn(BaseModel):
    body: str = Field(min_length=1, max_length=texting.MAX_BODY)


@router.get("/conversations")
async def conversations(ctx: CtxDep, db: DbDep, limit: int = 100):
    rows = (await db.execute(select(TextMessage).where(TextMessage.org_id == ctx.org.id,
                                                       TextMessage.status != "cancelled")
                             .order_by(TextMessage.created_at.desc()).limit(3000))).scalars().all()
    threads: dict[str, dict] = {}
    for r in rows:
        if r.status == "queued" or not r.phone:
            continue
        t = threads.get(r.phone)
        if t is None:
            if len(threads) >= min(max(limit, 1), 300):
                continue
            t = threads[r.phone] = {"phone": r.phone, "lead_id": r.lead_id, "last": r, "unread": 0, "replied": False}
        t["lead_id"] = t["lead_id"] or r.lead_id
        if r.direction == "in":
            t["replied"] = True
            if r.seen_at is None:
                t["unread"] += 1
    ids = {t["lead_id"] for t in threads.values() if t["lead_id"]}
    leads = {l.id: l for l in (await db.execute(select(Lead).where(Lead.id.in_(ids)))).scalars().all()} if ids else {}
    out = []
    for t in threads.values():
        lead, last = leads.get(t["lead_id"]), t["last"]
        out.append({"phone": t["phone"], "lead_id": str(lead.id) if lead else None,
                    "name": lead.name if lead else "", "opted_out": bool(lead and lead.sms_opt_out),
                    "last_body": last.body[:160], "last_direction": last.direction,
                    "last_at": (last.sent_at or last.created_at).isoformat(), "unread": t["unread"],
                    "replied": t["replied"]})
    return {"conversations": out}


def _phone_arg(phone: str) -> str:
    from app.services.contacts import normalize_phone

    p = normalize_phone(phone or "")
    if not p:
        raise HTTPException(status_code=400, detail="That isn't a phone number.")
    return p


async def _lead_for(db, org_id, phone: str) -> Lead | None:
    return (await db.execute(select(Lead).where(Lead.org_id == org_id, Lead.phone == phone)
                             .order_by(Lead.created_at.desc()))).scalars().first()


@router.get("/conversations/{phone}")
async def conversation(phone: str, ctx: CtxDep, db: DbDep):
    from sqlalchemy import update

    phone = _phone_arg(phone)
    rows = (await db.execute(select(TextMessage).where(TextMessage.org_id == ctx.org.id, TextMessage.phone == phone,
                                                       TextMessage.status != "cancelled")
                             .order_by(TextMessage.created_at.desc()).limit(300))).scalars().all()
    await db.execute(update(TextMessage).where(TextMessage.org_id == ctx.org.id, TextMessage.phone == phone,
                                               TextMessage.direction == "in", TextMessage.seen_at.is_(None))
                     .values(seen_at=texting.now()))
    await db.commit()
    lead = await _lead_for(db, ctx.org.id, phone)
    autos = {a.id: a.name for a in (await db.execute(select(TextAutomation).where(
        TextAutomation.org_id == ctx.org.id))).scalars().all()}
    return {
        "phone": phone, "name": lead.name if lead else "", "lead_id": str(lead.id) if lead else None,
        "blocked": await texting.blocked(db, lead, phone, ctx.org.id),
        "messages": [{
            "id": str(r.id), "direction": r.direction, "body": r.body, "status": r.status, "error": r.error,
            "at": (r.sent_at or r.send_at or r.created_at).isoformat(),
            "source": ("You" if r.user_id else autos.get(r.automation_id, "") if r.automation_id
                       else "Text blast" if r.blast_id else ""),
        } for r in reversed(rows)],
    }


@router.post("/conversations/{phone}/reply")
async def reply(phone: str, body: ReplyIn, ctx: CtxDep, db: DbDep):
    """Text a contact back from the inbox. Sent right away (a person is answering them)."""
    phone = _phone_arg(phone)
    conn = await texting.connection(db, ctx.org.id)
    if conn is None:
        raise HTTPException(status_code=409, detail="Connect Twilio or Telnyx first.")
    lead = await _lead_for(db, ctx.org.id, phone)
    why = await texting.blocked(db, lead, phone, ctx.org.id)
    if why:
        raise HTTPException(status_code=409, detail=f"Can't text them: {why}")
    msg = TextMessage(org_id=ctx.org.id, lead_id=lead.id if lead else None, phone=phone, direction="out",
                      body=body.body.strip(), status="queued", send_at=texting.now(), user_id=ctx.user.id)
    db.add(msg)
    await db.flush()
    await texting._send_one(db, conn, msg)
    await db.commit()
    if msg.status != "sent":
        raise HTTPException(status_code=400, detail=msg.error or "It didn't send.")
    return {"id": str(msg.id), "status": msg.status}


@router.post("/blasts")
async def create_blast(body: BlastIn, ctx: ManagerDep, db: DbDep):
    if not await texting.connection(db, ctx.org.id):
        raise HTTPException(status_code=409, detail="Connect Twilio or Telnyx first.")
    aud = {k: v for k, v in {"campaign_id": body.campaign_id, "tag": (body.tag or "").strip() or None}.items() if v}
    text = body.body.strip()
    if body.add_opt_out and "stop" not in text.lower():
        text = f"{text}\n{texting.OPT_OUT_LINE}"
    if not body.confirm:
        return {"recipients": len(await texting.audience(db, ctx.org.id, aud)), "preview": text}
    blast = await texting.start_blast(db, ctx.org.id, body.name.strip() or "Text blast", text, aud, ctx.user.id)
    await db.commit()
    log.info("text_blast_started", org_id=str(ctx.org.id), recipients=blast.total)
    return {"id": str(blast.id), "recipients": blast.total, "status": blast.status}


@router.post("/blasts/{blast_id}/cancel")
async def cancel_blast(blast_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    b = await db.get(TextBlast, blast_id)
    if b is None or b.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Blast not found.")
    n = 0
    for m in (await db.execute(select(TextMessage).where(TextMessage.blast_id == b.id,
                                                         TextMessage.status == "queued"))).scalars().all():
        m.status, m.error = "cancelled", "Blast stopped"
        n += 1
    b.status = "cancelled"
    await db.commit()
    return {"cancelled": n}


@router.post("/replies/connect")
async def connect_replies(ctx: ManagerDep, db: DbDep):
    """Point the texting number's incoming messages at BlackSync, so replies and STOPs are handled."""
    from app.services import secret_store, sms

    conn = await texting.connection(db, ctx.org.id)
    if conn is None:
        raise HTTPException(status_code=409, detail="Connect Twilio or Telnyx first.")
    url = inbound_url(texting.ensure_token(conn))
    secret = secret_store.decrypt_value(conn.secret_enc)
    try:
        if conn.provider == "twilio":
            found = await sms._twilio("GET", "/IncomingPhoneNumbers.json", conn.account_sid, secret,
                                      params={"PhoneNumber": conn.from_number})
            nums = found.get("incoming_phone_numbers") or []
            if not nums:
                raise HTTPException(status_code=400, detail="That number isn't in this Twilio account. Paste the "
                                    "reply URL into the number's messaging settings instead.")
            await sms._twilio("POST", f"/IncomingPhoneNumbers/{nums[0]['sid']}.json", conn.account_sid, secret,
                              data={"SmsUrl": url, "SmsMethod": "POST"})
        else:
            if not conn.messaging_profile_id:
                raise HTTPException(status_code=400, detail="Add your Telnyx messaging profile id, or paste the reply "
                                    "URL into the profile's inbound webhook.")
            await sms._telnyx("PATCH", f"/messaging_profiles/{conn.messaging_profile_id}", secret,
                              json={"webhook_url": url})
    except sms.SmsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return {"ok": True, "reply_url": url}


@router.post("/inbound/{token}")
async def inbound(token: str, request: Request, db: DbDep):
    """Replies from Twilio (form post) or Telnyx (JSON webhook). The token in the URL picks the account."""
    from app.models.messaging import MessagingConnection

    if len(token) < 16:
        raise HTTPException(status_code=404)
    conn = (await db.execute(select(MessagingConnection).where(MessagingConnection.inbound_token == token))
            ).scalar_one_or_none()
    if conn is None:
        raise HTTPException(status_code=404)
    frm = body = pid = ""
    if "json" in (request.headers.get("content-type") or ""):
        data = (await request.json() or {}).get("data") or {}
        if data.get("event_type") != "message.received":
            return {"ok": True}  # delivery receipts etc.
        p = data.get("payload") or {}
        frm, body, pid = (p.get("from") or {}).get("phone_number", ""), p.get("text") or "", p.get("id") or ""
    else:
        form = await request.form()
        frm, body, pid = str(form.get("From") or ""), str(form.get("Body") or ""), str(form.get("MessageSid") or "")
    if frm:
        await texting.receive(db, conn, frm, body, pid)
        await db.commit()
    if conn.provider == "twilio":
        return Response(content="<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response></Response>",
                        media_type="application/xml")
    return {"ok": True}
