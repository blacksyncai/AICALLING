"""
Internal router — called only by the voice worker over the private network
(it is not under /api, so the web app never proxies it to browsers).
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runtime import agent_to_runtime
from app.config import settings
from app.database import get_db
from app.models.agent import Agent

log = structlog.get_logger(__name__)
async def _internal_only(x_internal_token: Annotated[str | None, Header()] = None) -> None:
    """Only the voice worker in this container may call these (it knows the per-boot token)."""
    if settings.internal_token and not hmac.compare_digest(x_internal_token or "", settings.internal_token):
        raise HTTPException(status_code=403, detail="Forbidden")


router = APIRouter(prefix="/internal", tags=["internal"], include_in_schema=False,
                   dependencies=[Depends(_internal_only)])


class RecordingStatePayload(BaseModel):
    room_name: str
    state: Literal["recording", "ready", "failed"]


@router.post("/calls/{call_id}/recording-state")
async def worker_recording_state(call_id: uuid.UUID, body: RecordingStatePayload,
                                 db: Annotated[AsyncSession, Depends(get_db)]):
    from app.models.call_log import CallLog
    call = await db.get(CallLog, call_id)
    if not call or call.livekit_room_name != body.room_name:
        raise HTTPException(status_code=404, detail="Call not found")
    if call.recording_status not in ("worker_pending", "worker_recording", "worker_ready", "worker_failed"):
        raise HTTPException(status_code=409, detail="This call does not use worker recording")
    if call.recording_status in ("worker_ready", "worker_failed"):
        return {"ok": True}  # duplicate or late status updates cannot regress a finished recording
    call.recording_status = "worker_" + body.state
    if body.state == "failed":
        call.recording_key = None
    await db.commit()
    return {"ok": True}


class CallOutcomePayload(BaseModel):
    outcome: str  # see app.models.call_log.CALL_OUTCOMES
    qualification_score: int | None = None
    q_team_size: str = ""
    q_current_process: str = ""
    q_decision_maker: str = ""
    agreed_meeting_time: str = ""
    meeting_link: str | None = None
    prospect_email: str = ""
    transcript: list[dict] | None = None
    metrics: dict | None = None
    ended_at: float | None = None  # unix time the caller actually left (the report can lag behind)


@router.get("/agents/{agent_id}/runtime")
async def agent_runtime(agent_id: uuid.UUID, db: Annotated[AsyncSession, Depends(get_db)]):
    """Agent config, when it was too large to inline in the room metadata."""
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    from app.agent.runtime import runtime_for
    return await runtime_for(db, agent, secrets=True)


@router.post("/calls/{call_log_id}/live-event")
async def live_event(call_log_id: str, body: dict):
    """Live transcript events from the legacy worker path — accepted and dropped."""
    return {"ok": True}


@router.patch("/leads/{lead_id}")
async def lead_answer(lead_id: str, body: dict):
    """Qualification answers from the legacy worker path — kept in the call transcript instead."""
    return {"ok": True}


class InboundCallIn(BaseModel):
    trunk: str = ""
    original: str = ""
    to: str = ""
    from_number: str = ""
    room: str = ""


@router.post("/quiesce")
async def quiesce():
    """A deploy is replacing this instance (start.sh calls this on SIGTERM): stop dialing here so only the new
    instance places calls, while calls already in progress finish and report normally."""
    from app.routers.campaigns import quiesce_dialers

    stopped = quiesce_dialers()
    log.info("instance_quiesced", dialers_stopped=stopped)
    return {"dialers_stopped": stopped}


@router.post("/inbound-call")
async def inbound_call(body: InboundCallIn, db: Annotated[AsyncSession, Depends(get_db)]):
    """The worker asks who answers a call to this number; we log the call and hand back the agent config."""
    from app.services.inbound import route_call

    routed = await route_call(db, body.to, body.from_number, body.room, body.trunk, body.original)
    if not routed:
        raise HTTPException(status_code=404, detail="No agent answers this number")
    return routed


@router.get("/calls/{call_log_id}/caller-lookup")
async def caller_lookup_state(call_log_id: uuid.UUID, db: Annotated[AsyncSession, Depends(get_db)]):
    """A slow caller lookup's answer, once it lands (the agent is saying the hold line meanwhile)."""
    from app.models.call_log import CallLog

    call = await db.get(CallLog, call_log_id)
    if call is None:
        raise HTTPException(status_code=404, detail="Call not found")
    await db.refresh(call, ["extracted_data"])
    return (call.extracted_data or {}).get("_caller_lookup") or {"status": "none"}


@router.post("/calls/{call_log_id}/outcome")
async def call_outcome(
    call_log_id: str,
    body: CallOutcomePayload,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """The worker reports how a call ended; analysis, billing and webhooks follow."""
    from app.services.outbound_call import analyze_and_store, outbound_call_service

    log.info("call_outcome_reported", call_log_id=call_log_id, outcome=body.outcome)
    await outbound_call_service.update_call_outcome(
        call_log_id=call_log_id,
        outcome=body.outcome,
        transcript=body.transcript,
        meeting_link=body.meeting_link,
        qualification_score=body.qualification_score,
        agreed_meeting_time=body.agreed_meeting_time or None,
        prospect_email=body.prospect_email or None,
        metrics=body.metrics,
        ended_at=body.ended_at,
        db=db,
    )
    background_tasks.add_task(analyze_and_store, call_log_id)
    return {"message": "Outcome recorded", "call_log_id": call_log_id}


class TextIn(BaseModel):
    automation_id: str


@router.post("/calls/{call_log_id}/text")
async def send_text_during_call(call_log_id: uuid.UUID, body: TextIn, db: Annotated[AsyncSession, Depends(get_db)]):
    """The agent sends one of its during-call texts to the person it's talking to."""
    from app.models.call_log import CallLog
    from app.services import texting

    call = await db.get(CallLog, call_log_id)
    if call is None or call.org_id is None:
        return {"message": "Texting isn't available on this call. Don't promise a text."}
    return {"message": await texting.send_during_call(db, call, body.automation_id)}


# ── GoHighLevel calendar, for agents whose calendar is GHL (the voice worker never holds GHL credentials) ─────


@router.post("/ghl-calendar/{agent_id}/{op}")
async def ghl_calendar(agent_id: uuid.UUID, op: str, payload: dict, db: Annotated[AsyncSession, Depends(get_db)]):
    """slots | book | find | reschedule | cancel | confirm, on the agent's own account's GoHighLevel calendar.
    Answers {error: "rejected"|"unavailable", message} instead of raising, so the worker can tell "GHL said no"
    (nothing changed) from "no answer" (don't retry, don't claim success)."""
    from app.services import ghl_calendar as ghl
    from app.services.calendar import BookingRejected, CalendarUnavailable

    agent = await db.get(Agent, agent_id)
    if not agent:
        return {"error": "unavailable", "message": "Agent not found"}
    try:
        conn, cal_id, tz, user_id = await ghl.for_agent(db, agent)
        if op == "slots":
            slots = await ghl.fetch_slots(conn, cal_id, str(payload.get("preferred_date") or ""), tz,
                                          time_of_day=str(payload.get("time_of_day") or ""),
                                          time_=str(payload.get("time") or ""),
                                          exclude=set(payload.get("exclude") or []),
                                          count=int(payload.get("count") or 3), user_id=user_id)
            return {"slots": slots}
        if op == "book":
            out = await ghl.book(conn, cal_id, str(payload.get("start") or ""), name=str(payload.get("name") or ""),
                                 phone=str(payload.get("phone") or ""), email=str(payload.get("email") or ""),
                                 contact_id=str(payload.get("contact_id") or ""), tz=tz, user_id=user_id)
            log.info("ghl_booked", agent=str(agent.id), duplicate=out["duplicate"])
            return out
        if op == "find":
            cid = await ghl.find_contact(conn, contact_id=str(payload.get("contact_id") or ""),
                                         phone=str(payload.get("phone") or ""), email=str(payload.get("email") or ""))
            return {"bookings": await ghl.contact_appointments(conn, cid, tz) if cid else [], "contact_id": cid}
        uid = ghl.event_id_from(str(payload.get("uid") or ""))
        if not uid:
            return {"error": "rejected", "message": "Which appointment?"}
        if op == "reschedule":
            return await ghl.reschedule(conn, uid, str(payload.get("start") or ""), tz=tz)
        if op in ("cancel", "confirm"):
            await ghl.set_status(conn, uid, "cancelled" if op == "cancel" else "confirmed")
            return {"id": uid, "status": "cancelled" if op == "cancel" else "confirmed"}
        return {"error": "rejected", "message": f"Unknown operation {op}"}
    except BookingRejected as exc:
        return {"error": "rejected", "message": exc.reason, "slot_taken": exc.slot_taken, "status": exc.status}
    except CalendarUnavailable as exc:
        return {"error": "unavailable", "message": str(exc)}


# ── Apps through Nango (Google Calendar, Outlook, Calendly over OAuth): tokens stay on the API server ─────────


@router.post("/app-calendar/{agent_id}/{op}")
async def app_calendar(agent_id: uuid.UUID, op: str, payload: dict, db: Annotated[AsyncSession, Depends(get_db)]):
    """slots | book on the agent's own account's connected calendar app. Same error shape as /ghl-calendar."""
    import datetime as _dt

    from app.models.account import Organization
    from app.services import apps
    from app.services import calendar as cal
    from app.services.calendar import BookingRejected, CalendarUnavailable

    agent = await db.get(Agent, agent_id)
    if not agent:
        return {"error": "unavailable", "message": "Agent not found"}
    org = await db.get(Organization, agent.org_id)
    tz = agent.calendar_timezone or (org.timezone if org else None) or ""
    provider = agent.calendar_provider or ""
    try:
        if provider == "calendly":
            key = await apps.calendly_token(db, agent.org_id)
            etype = (agent.calcom_event_type_id or "").strip()
            if not etype:
                raise CalendarUnavailable("No Calendly event type is picked for this agent")
            if op == "slots":
                today = _dt.datetime.now(_dt.timezone.utc).date()
                first = today
                try:
                    if payload.get("preferred_date"):
                        first = max(_dt.date.fromisoformat(str(payload["preferred_date"])[:10]), today)
                except ValueError:
                    pass
                try:
                    starts = await cal._calendly_starts(key, etype, first)
                except Exception as exc:
                    raise CalendarUnavailable("Availability could not be verified") from exc
                picks = cal.choose_slots(starts, tz, str(payload.get("preferred_date") or ""),
                                         str(payload.get("time_of_day") or ""), str(payload.get("time") or ""),
                                         set(payload.get("exclude") or []), int(payload.get("count") or 3))
                return {"slots": [{"start": x, "label": cal._label(x, tz)} for x in picks]}
            if op == "book":
                try:
                    receipt = await cal._calendly_book(key, etype, str(payload.get("start") or ""),
                                                       str(payload.get("email") or ""), str(payload.get("name") or ""),
                                                       tz, str(payload.get("phone") or ""))
                except CalendarUnavailable:
                    raise
                except Exception as exc:
                    raise CalendarUnavailable("Booking result unavailable; do not retry automatically") from exc
                return {"receipt": receipt or "booked"}
            return {"error": "rejected", "message": f"Unknown operation {op}"}
        app_name = apps.CALENDAR_PROVIDERS.get(provider)
        conn = await apps.get(db, agent.org_id, app_name) if app_name else None
        if not conn:
            raise CalendarUnavailable("Calendar is not connected")
        if op == "slots":
            return {"slots": await apps.slots(conn, tz, preferred_date=str(payload.get("preferred_date") or ""),
                                              time_of_day=str(payload.get("time_of_day") or ""),
                                              time_=str(payload.get("time") or ""),
                                              exclude=set(payload.get("exclude") or []),
                                              count=int(payload.get("count") or 3))}
        if op == "book":
            business = ((agent.builder or {}).get("business_name") or (org.name if org else "")) or ""
            receipt = await apps.book(db, conn, str(payload.get("start") or ""), tz=tz,
                                      name=str(payload.get("name") or ""), email=str(payload.get("email") or ""),
                                      phone=str(payload.get("phone") or ""), business=business)
            log.info("app_calendar_booked", agent=str(agent.id), app=conn.app)
            return {"receipt": receipt}
        return {"error": "rejected", "message": f"Unknown operation {op}"}
    except BookingRejected as exc:
        return {"error": "rejected", "message": exc.reason, "slot_taken": exc.slot_taken, "status": exc.status}
    except CalendarUnavailable as exc:
        return {"error": "unavailable", "message": str(exc)}
