"""
Call triggers: a GoHighLevel workflow ("Custom Webhook" action) or an external AI agent asks BlackSync to have
an agent call someone (POST /api/v1/triggers, authenticated with the account's API key).

Events: new_lead, callback_request, appointment_confirmation, appointment_reminder, no_show, reactivation,
tag_added, stage_changed.

Every trigger is stored once per idempotency key (a repeated webhook answers "duplicate" and never calls twice),
checked against the account's do-not-call list and the contact's DND, and, for reactivation, against documented
consent. Calls only start inside the contact's local calling hours (8 AM–9 PM by their number) and at or after
`scheduled_for`; anything else waits in the queue (status "scheduled") and the sweeper places it when allowed.
A call that can't start yet (contact already on a call, caller numbers resting) is retried a few times.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import uuid

import structlog
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Organization
from app.models.agent import Agent
from app.models.crm import CallTrigger, CrmConnection
from app.models.lead import Lead
from app.services import quiet_hours, suppression
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)
UTC = dt.timezone.utc

EVENTS = ("new_lead", "callback_request", "appointment_confirmation", "appointment_reminder", "no_show",
          "reactivation", "tag_added", "stage_changed")
CONSENT_REQUIRED = {"reactivation"}
# Our own after-call updates (tags, pipeline moves) can fire GHL workflows. A tag / stage trigger for someone we
# called in the last LOOP_MINUTES is that echo, not a new reason to call: it's refused, so nothing loops.
LOOP_EVENTS, LOOP_MINUTES = {"tag_added", "stage_changed"}, 30
ORG_PER_MINUTE = 60          # triggers accepted per account per minute
MAX_ATTEMPTS = 4             # tries to start a call that couldn't start yet
RETRY_MINUTES = 10
_BACKGROUND: set = set()


class TriggerError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def body(self) -> dict:
        return {"error": self.code, "message": self.message}


def _s(v) -> str:
    return str(v).strip() if v is not None and not isinstance(v, (dict, list)) else ""


def _when(v) -> dt.datetime | None:
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            n = float(v)
            return dt.datetime.fromtimestamp(n / 1000 if n > 1e11 else n, UTC)
        d = dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        raise TriggerError(400, "invalid_payload", f"Not a valid date/time: {v!r}")
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def normalize(raw: dict) -> dict:
    """Our documented fields, or GoHighLevel's standard workflow webhook body (contact_id, first_name, phone,
    customData{…}, calendar{…}, location{id})."""
    if not isinstance(raw, dict):
        raise TriggerError(400, "invalid_payload", "Send a JSON object.")
    custom = raw.get("customData") if isinstance(raw.get("customData"), dict) else {}
    src = {**raw, **{k: v for k, v in custom.items() if k in ("event", "agent_id", "from_number", "scheduled_for", "idempotency_key",
                                                                 "notes", "consent_granted", "consent_source")}}
    cal = raw.get("calendar") if isinstance(raw.get("calendar"), dict) else {}
    appt = raw.get("appointment") if isinstance(raw.get("appointment"), dict) else {}
    appointment = {k: v for k, v in {
        "id": _s(appt.get("id") or cal.get("appointmentId") or cal.get("id")),
        "start": _s(appt.get("start") or cal.get("startTime")),
        "end": _s(appt.get("end") or cal.get("endTime")),
        "title": _s(appt.get("title") or cal.get("title")),
        "calendar_id": _s(appt.get("calendar_id") or cal.get("calendarId")),
        "status": _s(appt.get("status") or cal.get("status") or cal.get("appoinmentStatus")),
    }.items() if v}
    consent = raw.get("consent") if isinstance(raw.get("consent"), dict) else {}
    granted = consent.get("granted", src.get("consent_granted"))
    name = _s(raw.get("name") or raw.get("full_name")) or " ".join(
        x for x in (_s(raw.get("first_name")), _s(raw.get("last_name"))) if x)
    variables = raw.get("variables") if isinstance(raw.get("variables"), dict) else {}
    variables = {**{k: v for k, v in custom.items() if k not in src or k in variables}, **variables}
    variables = {str(k)[:64]: (v if isinstance(v, (int, float, bool)) else _s(v)[:500]) for k, v in variables.items()
                 if not isinstance(v, (dict, list))}
    event = _s(src.get("event") or src.get("trigger")).lower().replace(" ", "_").replace("-", "_")
    return {
        "event": event,
        "agent_id": _s(src.get("agent_id")),
        "from_number": _s(src.get("from_number")),
        "contact_id": _s(raw.get("ghl_contact_id") or raw.get("contact_id") or raw.get("contactId") or raw.get("id")),
        "name": name[:255], "phone": _s(raw.get("phone")), "email": _s(raw.get("email"))[:255],
        "location_id": _s((raw.get("location") or {}).get("id") if isinstance(raw.get("location"), dict)
                          else raw.get("location_id") or raw.get("locationId")),
        "appointment": appointment,
        "notes": _s(src.get("notes") or raw.get("crm_notes"))[:4000],
        "consent": {"granted": str(granted).lower() in ("true", "1", "yes", "y") if granted is not None else None,
                    "source": _s(consent.get("source") or src.get("consent_source"))[:255],
                    "timestamp": _s(consent.get("timestamp") or consent.get("at"))[:64],
                    "text": _s(consent.get("text"))[:1000]},
        "dnd": str(raw.get("dnd")).lower() in ("true", "1", "yes"),
        "tags": [t for t in raw.get("tags") or [] if isinstance(t, str)][:50] if isinstance(raw.get("tags"), list)
        else [t.strip() for t in _s(raw.get("tags")).split(",") if t.strip()],
        "variables": variables,
        "scheduled_for": _when(src.get("scheduled_for")),
        "idempotency_key": _s(src.get("idempotency_key"))[:128],
    }


def idem_key(t: dict, phone: str) -> str:
    if t["idempotency_key"]:
        return t["idempotency_key"]
    appt = t["appointment"]
    when = t["scheduled_for"].isoformat() if t["scheduled_for"] else dt.datetime.now(UTC).date().isoformat()
    parts = [t["event"], t["contact_id"] or phone, appt.get("id", ""), appt.get("start", ""), when]
    return "auto:" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:40]


async def _ghl_conn(db: AsyncSession, org_id: uuid.UUID) -> CrmConnection | None:
    return (await db.execute(select(CrmConnection).where(CrmConnection.org_id == org_id,
                                                         CrmConnection.provider == "highlevel"))).scalars().first()


async def _agent_for(db: AsyncSession, org: Organization, t: dict, conn: CrmConnection | None) -> Agent:
    agent_id = t["agent_id"] or (((conn.settings or {}).get("ghl") or {}).get("triggers") or {}).get(t["event"]) if conn \
        else t["agent_id"]
    if not agent_id:
        raise TriggerError(400, "agent_required",
                           f"Pass agent_id, or pick an agent for \"{t['event']}\" in the GoHighLevel integration settings.")
    try:
        agent = await db.get(Agent, uuid.UUID(str(agent_id)))
    except ValueError:
        agent = None
    if not agent or agent.org_id != org.id:
        raise TriggerError(404, "agent_not_found", "No agent with that id in this account.")
    return agent


async def _lead(db: AsyncSession, org: Organization, t: dict, phone: str) -> Lead:
    lead = (await db.execute(select(Lead).where(Lead.org_id == org.id, Lead.phone == phone)
                             .order_by(Lead.created_at.desc()))).scalars().first()
    if lead is None:
        lead = Lead(org_id=org.id, name=t["name"] or phone, phone=phone, email=t["email"],
                    intent_source="api", custom_fields={})
        db.add(lead)
    else:
        lead.name = lead.name if lead.name and lead.name != lead.phone else (t["name"] or lead.name)
        lead.email = lead.email or t["email"]
    fields = dict(lead.custom_fields or {})
    fields.update({k: v for k, v in t["variables"].items() if v not in (None, "")})
    appt = t["appointment"]
    for k, v in (("appointment_time", appt.get("start")), ("appointment_title", appt.get("title")),
                 ("appointment_id", appt.get("id")), ("crm_notes", t["notes"]), ("trigger_event", t["event"])):
        if v:
            fields[k] = v
    if t["consent"]["granted"]:
        fields["consent"] = {k: v for k, v in t["consent"].items() if v not in (None, "")}
    lead.custom_fields = fields
    if t["contact_id"]:
        lead.crm_refs = {**(lead.crm_refs or {}), "highlevel": t["contact_id"]}
    if t["tags"]:
        lead.tags = sorted(set(lead.tags or []) | set(t["tags"]))[:100]
    await db.flush()
    return lead


async def submit(db: AsyncSession, org: Organization, raw: dict, source: str = "api") -> tuple[int, dict]:
    """Validate and queue one trigger, starting the call now when allowed. Returns (http status, body)."""
    t = normalize(raw)
    if t["event"] not in EVENTS:
        raise TriggerError(400, "invalid_event", "event must be one of: " + ", ".join(EVENTS))
    phone = normalize_phone(t["phone"])
    if not phone:
        raise TriggerError(422, "phone_required", "A valid phone number is required.")
    conn = await _ghl_conn(db, org.id)
    if t["location_id"] and conn and (conn.config or {}).get("location_id") and \
            t["location_id"] != (conn.config or {}).get("location_id"):
        raise TriggerError(403, "wrong_location", "This webhook came from a GoHighLevel sub-account that isn't the "
                                                  "one connected to this BlackSync account.")
    agent = await _agent_for(db, org, t, conn)
    if t["from_number"]:
        from app.services.telephony import outbound_numbers
        if t["from_number"] not in {n.number for n in await outbound_numbers(db, org.id)}:
            raise TriggerError(400, "invalid_caller_id", "Select an active caller ID on this account.")
    key = idem_key(t, phone)
    seen = (await db.execute(select(CallTrigger).where(CallTrigger.org_id == org.id, CallTrigger.idem_key == key))
            ).scalars().first()
    if seen:
        return 200, {**to_dict(seen), "duplicate": True}
    since = dt.datetime.now(UTC) - dt.timedelta(minutes=1)
    recent = await db.scalar(select(func.count()).select_from(CallTrigger)
                             .where(CallTrigger.org_id == org.id, CallTrigger.created_at >= since))
    if (recent or 0) >= ORG_PER_MINUTE:
        raise TriggerError(429, "rate_limited", f"More than {ORG_PER_MINUTE} triggers a minute. Retry shortly.")
    if t["event"] in CONSENT_REQUIRED and not (t["consent"]["granted"] and (t["consent"]["source"] or t["consent"]["timestamp"])):
        raise TriggerError(422, "consent_required", "Reactivation calls need documented consent: consent.granted=true "
                                                    "and consent.source or consent.timestamp.")
    if t["dnd"] or await suppression.suppressed(db, org.id, [phone]):
        raise TriggerError(422, "suppressed", "This contact is on do-not-call / DND. No call was scheduled.")
    if t["event"] in LOOP_EVENTS:
        from app.models.call_log import CallLog

        since = dt.datetime.now(UTC) - dt.timedelta(minutes=LOOP_MINUTES)
        if await db.scalar(select(func.count()).select_from(CallLog).where(
                CallLog.org_id == org.id, CallLog.to_phone == phone, CallLog.started_at >= since)):
            raise TriggerError(409, "loop_guard", f"This contact had a BlackSync call in the last {LOOP_MINUTES} "
                                                  "minutes; a tag or stage change right after it is ignored.")
    lead = await _lead(db, org, t, phone)
    if lead.do_not_call:
        raise TriggerError(422, "suppressed", "This contact is marked do-not-call. No call was scheduled.")
    now = dt.datetime.now(UTC)
    row = CallTrigger(org_id=org.id, idem_key=key, event=t["event"], source=source, agent_id=agent.id, lead_id=lead.id,
                      status="scheduled", due_at=max(t["scheduled_for"] or now, now),
                      payload={**{k: v for k, v in t.items() if k != "scheduled_for"},
                               "scheduled_for": t["scheduled_for"].isoformat() if t["scheduled_for"] else None})
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        seen = (await db.execute(select(CallTrigger).where(CallTrigger.org_id == org.id, CallTrigger.idem_key == key))
                ).scalars().first()
        return 200, {**to_dict(seen), "duplicate": True} if seen else {"duplicate": True}
    if row.due_at <= now:
        await attempt(db, row, now)
    await db.commit()
    return (201 if row.status == "calling" else 202), {**to_dict(row), "duplicate": False}


def _next_allowed(phone: str, after: dt.datetime) -> dt.datetime:
    t = after
    for _ in range(96):  # up to 24 h ahead in 15-minute steps
        t += dt.timedelta(minutes=15)
        if quiet_hours.ok_to_call(phone, t):
            return t
    return after + dt.timedelta(hours=24)


async def attempt(db: AsyncSession, row: CallTrigger, now: dt.datetime | None = None) -> None:
    """Start the call for a due trigger, or reschedule / fail it. Never raises."""
    from app.services.accounts import InsufficientCredits
    from app.services.outbound_call import CallersResting, CallSetupError, DoNotCallBlocked, LeadBusy, call_service

    now = now or dt.datetime.now(UTC)
    lead = await db.get(Lead, row.lead_id) if row.lead_id else None
    agent = await db.get(Agent, row.agent_id) if row.agent_id else None
    if lead is None or agent is None:
        row.status, row.last_error = "failed", "The contact or agent no longer exists."
        return
    if (agent.status or "active") != "active":
        row.status, row.last_error = "failed", f"Agent \"{agent.name}\" is paused, so no call was placed."
        return
    if not quiet_hours.ok_to_call(lead.phone, now):
        row.due_at, row.last_error = _next_allowed(lead.phone, now), "Waiting for the contact's local calling hours."
        return
    row.attempts = (row.attempts or 0) + 1
    try:
        payload = row.payload or {}
        call = await call_service.dispatch_call(lead, db, agent=agent, from_number=payload.get("from_number") or None,
                                                variables=payload.get("variables"))
    except DoNotCallBlocked as exc:
        row.status, row.last_error = "skipped", str(exc)[:500]
        return
    except (LeadBusy, CallersResting) as exc:
        if row.attempts >= MAX_ATTEMPTS:
            row.status, row.last_error = "failed", str(exc)[:500]
        else:
            row.due_at, row.last_error = now + dt.timedelta(minutes=RETRY_MINUTES), str(exc)[:500]
        return
    except InsufficientCredits as exc:
        row.status, row.last_error = "failed", str(exc)[:500]
        return
    except (CallSetupError, ValueError) as exc:
        row.status, row.last_error = "failed", str(exc)[:500]
        return
    except Exception as exc:  # never let one trigger stop the queue
        log.warning("call_trigger_dispatch_failed", trigger=str(row.id), error=str(exc)[:300])
        row.status, row.last_error = "failed", "Something went wrong placing the call."
        return
    row.status, row.call_id, row.last_error = "calling", call.id, None


def to_dict(row: CallTrigger) -> dict:
    return {"id": str(row.id), "event": row.event, "status": row.status, "agent_id": str(row.agent_id or "") or None,
            "contact_id": str(row.lead_id or "") or None, "call_id": str(row.call_id) if row.call_id else None,
            "scheduled_for": row.due_at.isoformat() if row.due_at else None, "attempts": row.attempts or 0,
            "error": row.last_error, "idempotency_key": row.idem_key,
            "created_at": row.created_at.isoformat() if row.created_at else None}


async def run_due(now: dt.datetime | None = None) -> int:
    from app.database import AsyncSessionLocal

    now = now or dt.datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(select(CallTrigger.id).where(CallTrigger.status == "scheduled", CallTrigger.due_at <= now)
                                .order_by(CallTrigger.due_at).limit(50))).scalars().all()
    done = 0
    for tid in ids:
        async with AsyncSessionLocal() as db:
            row = await db.get(CallTrigger, tid)
            if row and row.status == "scheduled":
                await attempt(db, row, now)
                await db.commit()
                done += 1
    return done


async def _loop(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await run_due()
        except Exception as exc:
            log.warning("call_trigger_sweep_failed", error=str(exc)[:300])


def start_sweeper(interval: float = 60.0) -> asyncio.Task:
    task = asyncio.create_task(_loop(interval))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task


def dumps(body: dict) -> str:
    return json.dumps(body, default=str)
