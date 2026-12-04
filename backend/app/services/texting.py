"""
Texting on top of the account's own Twilio / Telnyx connection (MessagingConnection).

- Automations (TextAutomation): text during a call (the agent sends it when the moment comes), after a call
  (by result), or when nobody picks up. Several steps with waits make a sequence.
- Blasts (TextBlast): a one-off text to a list of contacts.
- Every outgoing text is a TextMessage row; the sender loop sends the due ones, never to someone who replied
  STOP, is do-not-call, or at a time it would be too early/late where they live.
- Replies come back through /api/texting/inbound/<token>: STOP opts them out, any reply ends sequences set to
  stop on reply.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import secrets
import uuid

import structlog
from sqlalchemy import select, update

from app.models.lead import Lead
from app.models.messaging import MessagingConnection, TextAutomation, TextBlast, TextMessage
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)
UTC = dt.timezone.utc

TRIGGERS = ("during_call", "after_call", "no_answer")
# Nobody talked: the "couldn't reach you" texts.
NO_ANSWER = {"no_answer", "voicemail", "busy", "screened"}
# Never text after these.
NEVER = {"do_not_call", "wrong_number", "failed"}
STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "stop all", "optout", "opt out", "opt-out"}
START_WORDS = {"start", "unstop", "yes"}
MAX_BODY = 640
SEND_BATCH = 40
OPT_OUT_LINE = "Reply STOP to opt out."
_VAR = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_BACKGROUND: set[asyncio.Task] = set()


def now() -> dt.datetime:
    return dt.datetime.now(UTC)


def _aware(d: dt.datetime | None) -> dt.datetime | None:
    return d.replace(tzinfo=UTC) if d is not None and d.tzinfo is None else d


# ── Templates ─────────────────────────────────────────────────────────────────

def variables(lead: Lead | None, *, agent_name: str = "", business_name: str = "", meeting_time: str = "",
              meeting_link: str = "") -> dict:
    from app.agent.runtime import lead_variables, with_derived

    out = with_derived(lead_variables(lead)) if lead is not None else {}
    out = {k: str(v) for k, v in out.items() if isinstance(v, (str, int, float)) and v not in (None, "")}
    first = (out.get("name") or out.get("full_name") or "").split(" ")[0]
    out.setdefault("first_name", first)
    out.update({k: v for k, v in {"agent_name": agent_name, "business_name": business_name,
                                  "meeting_time": meeting_time, "meeting_link": meeting_link}.items() if v})
    return out


def render(body: str, values: dict) -> str:
    """Fill {{placeholders}}; a missing one is dropped cleanly ("Hi {{first_name}}," → "Hi,")."""
    text = _VAR.sub(lambda m: values.get(m.group(1), ""), body or "")
    text = re.sub(r"[ \t]+([,.!?])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()[:MAX_BODY]


def placeholders(body: str) -> list[str]:
    return sorted({m.group(1) for m in _VAR.finditer(body or "")})


# ── Connection ────────────────────────────────────────────────────────────────

async def connection(db, org_id) -> MessagingConnection | None:
    return (await db.execute(select(MessagingConnection).where(MessagingConnection.org_id == org_id))).scalar_one_or_none()


def ensure_token(conn: MessagingConnection) -> str:
    if not conn.inbound_token:
        conn.inbound_token = secrets.token_urlsafe(24)
    return conn.inbound_token


async def _send_one(db, conn: MessagingConnection, msg: TextMessage) -> None:
    from app.services import secret_store, sms

    try:
        msg.provider_message_id = (await sms.send(conn.provider, conn.account_sid,
                                                  secret_store.decrypt_value(conn.secret_enc), conn.from_number,
                                                  msg.phone, msg.body, conn.messaging_profile_id))[:64]
        msg.status, msg.sent_at, msg.error = "sent", now(), None
        conn.last_sent_at, conn.last_error = msg.sent_at, None
    except sms.SmsError as exc:
        msg.status, msg.error = "failed", str(exc)[:500]
        conn.last_error = str(exc)[:500]
    except Exception as exc:  # network etc.: one try, never a silent double send
        log.warning("text_send_failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        msg.status, msg.error = "failed", "Couldn't reach the texting provider."


async def blocked(db, lead: Lead | None, phone: str, org_id) -> str | None:
    """Why this person must not be texted, or None."""
    from app.services.suppression import suppressed

    if not phone:
        return "No phone number."
    if lead is not None and lead.sms_opt_out:
        return "They replied STOP."
    if lead is not None and lead.do_not_call:
        return "On the do-not-call list."
    if await suppressed(db, org_id, [phone]):
        return "On the do-not-call list."
    return None


# ── Queueing ──────────────────────────────────────────────────────────────────

async def _active_or_done(db, lead_id, automation_id, *, ever: bool) -> bool:
    q = select(TextMessage.id).where(TextMessage.lead_id == lead_id, TextMessage.automation_id == automation_id,
                                     TextMessage.direction == "out")
    if not ever:
        q = q.where(TextMessage.status == "queued")
    return (await db.execute(q.limit(1))).first() is not None


def _steps(automation: TextAutomation) -> list[dict]:
    out = []
    for s in automation.steps or []:
        if isinstance(s, dict) and (s.get("body") or "").strip():
            out.append({"delay_minutes": max(0, int(s.get("delay_minutes") or 0)), "body": s["body"]})
    return out


async def start_sequence(db, automation: TextAutomation, lead: Lead | None, phone: str, values: dict, *,
                         call_id=None, agent_id=None, at: dt.datetime | None = None) -> int:
    """Queue every step of an automation for one contact. Returns texts queued."""
    when = at or now()
    count = 0
    for i, step in enumerate(_steps(automation)):
        when = when + dt.timedelta(minutes=step["delay_minutes"])
        body = render(step["body"], values)
        if not body:
            continue
        db.add(TextMessage(org_id=automation.org_id, lead_id=lead.id if lead else None, phone=phone, body=body,
                           status="queued", send_at=when, automation_id=automation.id, step=i, call_id=call_id,
                           agent_id=agent_id))
        count += 1
    return count


async def cancel_queued(db, lead_id, *, triggers: tuple[str, ...] | None = None, reply_only: bool = False) -> int:
    """Cancel a contact's waiting texts (all, or only those from automations with these triggers)."""
    if lead_id is None:
        return 0
    q = select(TextMessage).where(TextMessage.lead_id == lead_id, TextMessage.status == "queued",
                                  TextMessage.automation_id.is_not(None))
    rows = (await db.execute(q)).scalars().all()
    if not rows:
        return 0
    autos = {a.id: a for a in (await db.execute(select(TextAutomation).where(
        TextAutomation.id.in_({r.automation_id for r in rows})))).scalars().all()}
    n = 0
    for r in rows:
        a = autos.get(r.automation_id)
        if triggers and (a is None or a.trigger not in triggers):
            continue
        if reply_only and a is not None and not a.stop_on_reply:
            continue
        r.status, r.error = "cancelled", "Stopped"
        n += 1
    return n


async def automations_for(db, org_id, agent_id, trigger: str) -> list[TextAutomation]:
    q = select(TextAutomation).where(TextAutomation.org_id == org_id, TextAutomation.enabled.is_(True),
                                     TextAutomation.trigger == trigger)
    rows = (await db.execute(q.order_by(TextAutomation.created_at))).scalars().all()
    aid = str(agent_id) if agent_id else ""
    return [a for a in rows if a.agent_id is None or str(a.agent_id) == aid]


async def tools_for(db, agent) -> list[dict]:
    """The texts an agent can send during a call: [{id, name, when}] (empty when texting isn't connected)."""
    if agent is None or not await connection(db, agent.org_id):
        return []
    return [{"id": str(a.id), "name": a.name or "Text", "when": a.when or ""}
            for a in await automations_for(db, agent.org_id, agent.id, "during_call") if _steps(a)]


async def after_call(data: dict, org_id) -> int:
    """A call finished: start the matching after-call or no-answer texts, and stop ones that no longer fit."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization

    outcome = data.get("outcome") or ""
    contact = data.get("contact") or {}
    phone = normalize_phone(data.get("to_phone") or contact.get("phone") or "")
    if not phone or data.get("direction") == "web":
        return 0
    started = 0
    async with AsyncSessionLocal() as db:
        conn = await connection(db, org_id)
        lead = await db.get(Lead, uuid.UUID(contact["id"])) if contact.get("id") else None
        if lead is not None and lead.org_id != org_id:
            lead = None
        if outcome in NEVER:
            await cancel_queued(db, lead.id if lead else None)
            await db.commit()
            return 0
        if outcome not in NO_ANSWER:
            # They talked to the agent: "couldn't reach you" texts no longer make sense.
            await cancel_queued(db, lead.id if lead else None, triggers=("no_answer",))
        if conn is None:
            await db.commit()
            return 0
        trigger = "no_answer" if outcome in NO_ANSWER else "after_call"
        autos = await automations_for(db, org_id, data.get("agent_id"), trigger)
        if trigger == "after_call":
            autos = [a for a in autos if not a.outcomes or outcome in (a.outcomes or [])]
        if autos and not await blocked(db, lead, phone, org_id):
            org = await db.get(Organization, org_id)
            values = variables(lead, agent_name=(data.get("agent_name") or "").split(" · ")[-1],
                               business_name=(org.name if org else "") or "",
                               meeting_time=data.get("meeting_time") or "", meeting_link=data.get("meeting_link") or "")
            for a in autos:
                if lead is not None and await _active_or_done(db, lead.id, a.id, ever=a.once_per_contact):
                    continue
                started += await start_sequence(db, a, lead, phone, values, call_id=_uuid(data.get("call_id")),
                                                agent_id=_uuid(data.get("agent_id")))
        await db.commit()
    return started


def schedule_after_call(org_id, data: dict) -> None:
    if not org_id:
        return

    async def run():
        try:
            await after_call(data, org_id)
        except Exception as exc:
            log.warning("texting_after_call_failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")

    task = asyncio.create_task(run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def send_during_call(db, call, automation_id: str) -> str:
    """The agent asked to send a during-call text. Sends it right away. Returns what to tell the agent."""
    from app.models.account import Organization
    from app.models.agent import Agent

    auto = await db.get(TextAutomation, _uuid(automation_id)) if _uuid(automation_id) else None
    if auto is None or auto.org_id != call.org_id or auto.trigger != "during_call" or not auto.enabled:
        return "That text isn't set up. Don't promise a text."
    conn = await connection(db, call.org_id)
    if conn is None:
        return "Texting isn't connected. Don't promise a text."
    lead = await db.get(Lead, call.lead_id) if call.lead_id else None
    phone = normalize_phone((call.from_phone if call.call_type == "inbound" else call.to_phone) or "")
    why = await blocked(db, lead, phone, call.org_id)
    if why:
        return f"Not sent: {why}"
    already = (await db.execute(select(TextMessage.id).where(
        TextMessage.call_id == call.id, TextMessage.automation_id == auto.id, TextMessage.status.in_(("sent", "queued"))
    ).limit(1))).first()
    if already:
        return "Already sent on this call. Tell them it's on its way."
    org = await db.get(Organization, call.org_id)
    agent = await db.get(Agent, call.agent_id) if call.agent_id else None
    values = variables(lead, agent_name=(agent.name if agent else "").split(" · ")[-1],
                       business_name=(org.name if org else "") or "", meeting_time=call.agreed_meeting_time or "",
                       meeting_link=call.meeting_link or "")
    steps = _steps(auto)
    if not steps:
        return "That text has no message. Don't promise a text."
    msg = TextMessage(org_id=call.org_id, lead_id=lead.id if lead else None, phone=phone,
                      body=render(steps[0]["body"], values), status="queued", send_at=now(), automation_id=auto.id,
                      step=0, call_id=call.id, agent_id=call.agent_id)
    db.add(msg)
    await _send_one(db, conn, msg)
    # Any further steps follow on their own schedule.
    if len(steps) > 1:
        when = now()
        for i, step in enumerate(steps[1:], start=1):
            when += dt.timedelta(minutes=step["delay_minutes"])
            db.add(TextMessage(org_id=call.org_id, lead_id=msg.lead_id, phone=phone, body=render(step["body"], values),
                               status="queued", send_at=when, automation_id=auto.id, step=i, call_id=call.id,
                               agent_id=call.agent_id))
    await db.commit()
    if msg.status != "sent":
        return "The text didn't go through. Don't say it was sent; offer to have the team follow up."
    return "Sent. Tell them it should be on their phone now."


# ── Blasts ────────────────────────────────────────────────────────────────────

async def audience(db, org_id, aud: dict | None) -> list[Lead]:
    q = select(Lead).where(Lead.org_id == org_id)
    aud = aud or {}
    if aud.get("campaign_id"):
        q = q.where(Lead.campaign_id == _uuid(aud["campaign_id"]))
    leads = (await db.execute(q.limit(5000))).scalars().all()
    if aud.get("tag"):
        tag = aud["tag"].strip().lower()
        leads = [l for l in leads if tag in {str(t).strip().lower() for t in (l.tags or [])}]
    return [l for l in leads if l.phone and not l.sms_opt_out and not l.do_not_call]


async def start_blast(db, org_id, name: str, body: str, aud: dict | None, user_id=None, *,
                      gap_seconds: float = 3.0) -> TextBlast:
    from app.models.account import Organization
    from app.services.suppression import suppressed

    leads = await audience(db, org_id, aud)
    dnc = await suppressed(db, org_id, [l.phone for l in leads])
    org = await db.get(Organization, org_id)
    blast = TextBlast(org_id=org_id, name=name[:120], body=body, audience=aud or {}, created_by=user_id)
    db.add(blast)
    await db.flush()
    when, seen, n = now(), set(), 0
    for lead in leads:
        phone = normalize_phone(lead.phone)
        if not phone or phone in dnc or phone in seen:
            continue
        seen.add(phone)
        text = render(body, variables(lead, business_name=(org.name if org else "") or ""))
        if not text:
            continue
        db.add(TextMessage(org_id=org_id, lead_id=lead.id, phone=phone, body=text, status="queued",
                           send_at=when + dt.timedelta(seconds=gap_seconds * n), blast_id=blast.id))
        n += 1
    blast.total = n
    blast.status = "sending" if n else "done"
    return blast


# ── Sender ────────────────────────────────────────────────────────────────────

def _next_ok(phone: str, at: dt.datetime) -> dt.datetime:
    from app.services.quiet_hours import ok_to_call

    probe = at
    for _ in range(48):
        probe += dt.timedelta(minutes=30)
        if ok_to_call(phone, probe):
            return probe
    return at + dt.timedelta(hours=12)


async def send_due(db, at: dt.datetime | None = None) -> int:
    """Send the texts that are due. Returns how many went out."""
    from app.services.quiet_hours import ok_to_call

    at = at or now()
    rows = (await db.execute(select(TextMessage).where(TextMessage.status == "queued", TextMessage.send_at <= at)
                             .order_by(TextMessage.send_at).limit(SEND_BATCH))).scalars().all()
    conns: dict = {}
    sent = 0
    for msg in rows:
        if msg.org_id not in conns:
            conns[msg.org_id] = await connection(db, msg.org_id)
        conn = conns[msg.org_id]
        if conn is None:
            msg.status, msg.error = "failed", "Texting isn't connected."
            continue
        lead = await db.get(Lead, msg.lead_id) if msg.lead_id else None
        why = await blocked(db, lead, msg.phone, msg.org_id)
        if why:
            msg.status, msg.error = "cancelled", why
            continue
        if not ok_to_call(msg.phone, at):
            msg.send_at = _next_ok(msg.phone, at)  # too early/late where they live: wait for the morning
            continue
        await _send_one(db, conn, msg)
        sent += msg.status == "sent"
        await db.commit()
    await _finish_blasts(db)
    await db.commit()
    return sent


async def _finish_blasts(db) -> None:
    for blast in (await db.execute(select(TextBlast).where(TextBlast.status == "sending"))).scalars().all():
        waiting = (await db.execute(select(TextMessage.id).where(TextMessage.blast_id == blast.id,
                                                                 TextMessage.status == "queued").limit(1))).first()
        if not waiting:
            blast.status = "done"


def start_worker(interval: float = 20.0) -> asyncio.Task:
    async def loop():
        from app.database import AsyncSessionLocal

        await asyncio.sleep(15)
        while True:
            try:
                async with AsyncSessionLocal() as db:
                    await send_due(db)
            except Exception as exc:
                log.warning("texting_worker_failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(interval)
    return asyncio.create_task(loop())


# ── Replies ───────────────────────────────────────────────────────────────────

async def receive(db, conn: MessagingConnection, from_phone: str, body: str, provider_id: str = "") -> TextMessage:
    """A contact texted back. STOP opts them out of every text; any reply ends sequences set to stop on reply."""
    phone = normalize_phone(from_phone)
    lead = (await db.execute(select(Lead).where(Lead.org_id == conn.org_id, Lead.phone == phone)
                             .order_by(Lead.updated_at.desc() if hasattr(Lead, "updated_at") else Lead.created_at.desc())
                             )).scalars().first()
    msg = TextMessage(org_id=conn.org_id, lead_id=lead.id if lead else None, phone=phone, direction="in",
                      body=(body or "")[:2000], status="received", sent_at=now(), provider_message_id=provider_id[:64])
    db.add(msg)
    word = re.sub(r"[^a-z ]", "", (body or "").strip().lower()).strip()
    if word in STOP_WORDS:
        if lead is not None:
            lead.sms_opt_out = True
        await db.execute(update(TextMessage).where(TextMessage.org_id == conn.org_id, TextMessage.phone == phone,
                                                   TextMessage.status == "queued")
                         .values(status="cancelled", error="They replied STOP."))
    elif word in START_WORDS and lead is not None and lead.sms_opt_out:
        lead.sms_opt_out = False
    elif lead is not None:
        await cancel_queued(db, lead.id, reply_only=True)
    return msg


def _uuid(v):
    try:
        return uuid.UUID(str(v)) if v else None
    except (ValueError, TypeError):
        return None
