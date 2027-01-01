"""
Calls router — call history (phone, browser and campaign calls) with
transcripts and post-call analysis, plus the dashboard overview.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import date as Date, datetime, timedelta, timezone
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.services.billing.credits import exact, exact_balance_milli
from app.services.public_errors import public_summary
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.services.auth import CtxDep, DbDep, ManagerDep
from app.services.reporting import local_day_bounds, org_zone

router = APIRouter(prefix="/api/calls", tags=["calls"])


def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


async def _attach_breakdown(db, items: list[dict]) -> None:
    """How each call's credits add up: AI time, phone line fee, free browser-test seconds."""
    from app.models.billing import CallUsage

    ids = [uuid.UUID(i["id"]) for i in items]
    if not ids:
        return
    rows = (await db.execute(select(CallUsage).where(CallUsage.call_id.in_(ids)))).scalars().all()
    by_id = {str(u.call_id): u for u in rows}
    for i in items:
        u = by_id.get(i["id"])
        i["credit_breakdown"] = None if u is None else {
            "rate": u.credit_rate,
            "ai": round((u.credits_exact_milli - (u.phone_fee_milli or 0)) / 1000, 3),
            "phone_fee": round((u.phone_fee_milli or 0) / 1000, 3),
            "free_seconds": u.free_seconds or 0,
            "billed_seconds": u.connected_seconds,
        }


def _credits_used(c: CallLog) -> float | None:
    from app.services.billing.credits import UNBILLED_OUTCOMES

    if c.credits_used_milli is not None:
        return round(c.credits_used_milli / 1000, 3)
    if c.call_type not in ("outbound", "inbound") or c.credits_charged is None:
        return None
    seconds = int(c.duration_seconds or 0)
    if c.outcome in UNBILLED_OUTCOMES or (c.answered_at is None and seconds == 0) or c.credit_rate is None:
        return 0.0
    return round(round(seconds * c.credit_rate * 1000 / 60) / 1000, 3)


def _without_voice_tags(transcript: list) -> list:
    """Older calls stored the agent's voice-direction tags (<emotion value="happy"/>) in its lines: hide them."""
    import re

    out = []
    for t in transcript:
        if isinstance(t, dict) and t.get("role") == "assistant" and "<emotion" in str(t.get("text") or ""):
            text = re.sub(r"<emotion[^>]*>?", "", t["text"]).strip()
            if not text:
                continue
            t = {**t, "text": text}
        out.append(t)
    return out


def _recording_link(c: CallLog) -> str | None:
    from app.services import recordings

    return recordings.link_for(c)


def call_to_dict(c: CallLog, lead: Lead | None, agent: Agent | None, campaign: Campaign | None,
                 full: bool = False) -> dict:
    d = {
        "id": str(c.id),
        "call_type": c.call_type or "outbound",
        # Credits an admin gave back for this call.
        "credits_refunded": round(sum(int(r.get("milli") or 0) for r in ((c.response_analysis or {}).get("_refunds") or [])) / 1000, 3),
        "refund_note": next((r.get("note") for r in reversed((c.response_analysis or {}).get("_refunds") or [])
                             if r.get("note")), None),
        # Smart Callback Recognition: this inbound call returned an earlier outbound call.
        "callback": bool(c.call_type == "inbound" and (c.callback_of or c.callback_match)),
        "callback_of": str(c.callback_of) if c.callback_of else None,
        "callback_match": c.callback_match,
        "status": c.status,
        "outcome": c.outcome,
        "response_analysis": {k: v for k, v in (c.response_analysis or {}).items() if not k.startswith("_")} or None,
        "sentiment": c.sentiment,
        "summary": public_summary(c.status, c.summary),
        "duration_seconds": c.duration_seconds,
        # Inbound: the contact is the caller; to_phone is our own number.
        "to_phone": (c.from_phone if c.call_type == "inbound" else c.to_phone) or (lead.phone if lead else None),
        "original_dialed_number": getattr(c, "original_dialed_number", None),
        "our_number": c.to_phone if c.call_type == "inbound" else c.from_phone,
        "contact_name": lead.name if lead else ("Browser test" if c.call_type == "web" else None),
        "contact_company": lead.company if lead else None,
        "agent_id": str(c.agent_id) if c.agent_id else None,
        "agent_name": agent.name if agent else None,
        "campaign_id": str(c.campaign_id) if c.campaign_id else None,
        "campaign_name": campaign.name if campaign else None,
        "meeting_link": c.meeting_link,
        "agreed_meeting_time": c.agreed_meeting_time,
        "started_at": _iso(c.started_at),
        "ended_at": _iso(c.ended_at),
        "credits_charged": c.credits_charged,
        # Exact credits this call used (per second at its rate); 0 when it never connected.
        "credits_used": _credits_used(c),
        "lead_id": str(c.lead_id) if c.lead_id else None,
        "has_recording": bool(c.recording_key),
        "recording_url": _recording_link(c),
    }
    if full:
        d["transcript"] = _without_voice_tags(c.transcript or [])
        d["extracted_data"] = c.extracted_data or {}
        d["dnc_override"] = (c.extracted_data or {}).get("_dnc_override")
        d["metrics"] = c.metrics or None
        d["prospect_email"] = c.prospect_email
        d["livekit_room_name"] = c.livekit_room_name
        d["from_phone"] = c.from_phone
    return d


def _joined(org_id):
    return (
        select(CallLog, Lead, Agent, Campaign)
        .where(CallLog.org_id == org_id)
        .outerjoin(Lead, Lead.id == CallLog.lead_id)
        .outerjoin(Agent, Agent.id == CallLog.agent_id)
        .outerjoin(Campaign, Campaign.id == CallLog.campaign_id)
    )


_ORDER = {
    "newest": (CallLog.started_at.desc(),),
    "longest": (func.coalesce(CallLog.duration_seconds, 0).desc(), CallLog.started_at.desc()),
    "shortest": (func.coalesce(CallLog.duration_seconds, 0).asc(), CallLog.started_at.desc()),
}


def _range_bound(value: datetime, zone, *, end: bool = False) -> datetime:
    """Naive picker values use the organization's zone; offset values are exact instants.

    At a repeated DST hour, include both occurrences: earlier start, later end.
    Reject nonexistent wall times rather than silently moving the user's range.
    """
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    local = value.replace(tzinfo=zone, fold=1 if end else 0)
    utc = local.astimezone(timezone.utc)
    if utc.astimezone(zone).replace(tzinfo=None) != value:
        raise HTTPException(status_code=400, detail="That time does not exist in your account time zone because of daylight saving. Choose another time.")
    return utc


@router.get("/")
async def list_calls(
    ctx: CtxDep, db: DbDep,
    agent_id: uuid.UUID | None = None,
    campaign_id: uuid.UUID | None = None,
    outcome: str | None = None,
    next_action: str | None = None,
    reason: str | None = None,
    call_type: str | None = None,
    # A calendar day (YYYY-MM-DD) in the organization's reporting time zone.
    day: Date | None = Query(default=None, alias="date"),
    started_from: datetime | None = None,
    started_before: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort: str = Query(default="newest", pattern="^(newest|longest|shortest)$"),
):
    if day and (started_from is not None or started_before is not None):
        raise HTTPException(status_code=400, detail="Choose a calendar day or a date/time range, not both.")
    zone = org_zone(ctx.org)
    lower = _range_bound(started_from, zone) if started_from is not None else None
    upper = _range_bound(started_before, zone, end=True) if started_before is not None else None
    if lower is not None and upper is not None and lower >= upper:
        raise HTTPException(status_code=400, detail="The end must be after the start.")
    stmt = _joined(ctx.org.id)
    count_stmt = select(func.count()).select_from(CallLog).where(CallLog.org_id == ctx.org.id)
    filters = []
    if agent_id:
        filters.append(CallLog.agent_id == agent_id)
    if campaign_id:
        filters.append(CallLog.campaign_id == campaign_id)
    if outcome:
        filters.append(CallLog.outcome == outcome)
    if next_action:
        from app.services.response_review import NEXT_ACTIONS
        if next_action not in NEXT_ACTIONS:
            raise HTTPException(422, "Choose a supported next action.")
        filters += [CallLog.response_analysis["version"].as_integer() == 1,
                    CallLog.response_analysis["next_action"].as_string() == next_action]
    if reason:
        filters.append(CallLog.response_analysis["reason"].as_string() == reason)
    if call_type:
        filters.append(CallLog.call_type == call_type)
    if day:
        start, end = local_day_bounds(day, org_zone(ctx.org))
        filters += [CallLog.started_at >= start, CallLog.started_at < end]
    if lower is not None:
        filters.append(CallLog.started_at >= lower)
    if upper is not None:
        filters.append(CallLog.started_at < upper)
    for f in filters:
        stmt = stmt.where(f)
        count_stmt = count_stmt.where(f)
    total = (await db.execute(count_stmt)).scalar_one()
    rows = await db.execute(
        stmt.order_by(*_ORDER[sort]).offset((page - 1) * page_size).limit(page_size)
    )
    items = [call_to_dict(c, l, a, cp) for c, l, a, cp in rows.all()]
    await _attach_breakdown(db, items)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/reasons")
async def call_reasons(ctx: CtxDep, db: DbDep, campaign_id: uuid.UUID | None = None, agent_id: uuid.UUID | None = None,
                       days: int = Query(default=90, ge=1, le=365)):
    """Why contacts said no or not now (already sold, working with an agent...), counted per reason."""
    from datetime import timedelta, timezone as tz

    from app.services.call_reasons import REASONS

    key = CallLog.response_analysis["reason"].as_string()
    stmt = select(key, func.count()).where(CallLog.org_id == ctx.org.id, key.is_not(None),
                                           CallLog.started_at >= datetime.now(tz.utc) - timedelta(days=days))
    if campaign_id:
        stmt = stmt.where(CallLog.campaign_id == campaign_id)
    if agent_id:
        stmt = stmt.where(CallLog.agent_id == agent_id)
    rows = (await db.execute(stmt.group_by(key))).all()
    counts = sorted(((r, n) for r, n in rows if r in REASONS), key=lambda x: -x[1])
    return {"reasons": [{"reason": r, "label": REASONS[r], "count": n} for r, n in counts],
            "total": sum(n for _, n in counts), "labels": REASONS}


@router.get("/overview")
async def overview(ctx: CtxDep, db: DbDep, days: int = Query(default=30, ge=1, le=365)):
    """Dashboard KPIs for the window plus the previous window (for trends), computed in
    Python so it works on SQLite and Postgres alike."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    prev_since = since - timedelta(days=days)
    rows = (await db.execute(
        select(CallLog.started_at, CallLog.outcome, CallLog.duration_seconds)
        .where(CallLog.org_id == ctx.org.id, CallLog.started_at >= prev_since)
    )).all()

    def _aware(d: datetime | None) -> datetime | None:
        return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d

    cur = [r for r in rows if r.started_at and _aware(r.started_at) >= since]
    prev = [r for r in rows if r.started_at and _aware(r.started_at) < since]
    positive = {"meeting_booked", "qualified", "interested", "transferred"}
    # A "meaningful conversation": a real back-and-forth (30s+) that wasn't voicemail,
    # or any call that ended with a positive outcome or a follow-up.
    follow_up = {"callback", "interested"}
    dead = {"voicemail", "no_answer", "screened", "failed"}

    def meaningful(c) -> bool:
        if c.outcome in positive or c.outcome in follow_up:
            return True
        return (c.duration_seconds or 0) >= 30 and c.outcome not in dead

    def summarize(calls: list) -> dict:
        connected = [c for c in calls if (c.duration_seconds or 0) > 0]
        seconds = sum(c.duration_seconds or 0 for c in calls)
        wins = sum(1 for c in calls if c.outcome in positive)
        return {
            "total_calls": len(calls),
            "connected_calls": len(connected),
            "total_minutes": round(seconds / 60, 1),
            "avg_duration_seconds": round(seconds / len(connected)) if connected else 0,
            "meetings_booked": sum(1 for c in calls if c.outcome == "meeting_booked"),
            "success_rate": round(wins / len(connected), 4) if connected else 0,
            "connect_rate": round(len(connected) / len(calls), 4) if calls else 0,
            "meaningful_calls": sum(1 for c in calls if meaningful(c)),
            "follow_ups": sum(1 for c in calls if c.outcome in follow_up),
        }

    per_day: dict[str, dict] = {}
    for i in range((2 if days == 1 else min(days, 90)) - 1, -1, -1):
        key = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        per_day[key] = {"date": key, "calls": 0, "connected": 0, "booked": 0}
    for c in cur:
        key = _aware(c.started_at).strftime("%Y-%m-%d")
        if key in per_day:
            per_day[key]["calls"] += 1
            if (c.duration_seconds or 0) > 0:
                per_day[key]["connected"] += 1
            if c.outcome == "meeting_booked":
                per_day[key]["booked"] += 1

    org_id = ctx.org.id
    agents_n = (await db.execute(select(func.count()).select_from(Agent).where(Agent.org_id == org_id))).scalar_one()
    campaigns_n = (await db.execute(
        select(func.count()).select_from(Campaign).where(Campaign.org_id == org_id, Campaign.status == "running")
    )).scalar_one()
    lead_dates = (await db.execute(select(Lead.created_at).where(Lead.org_id == org_id))).scalars().all()
    new_leads = sum(1 for d in lead_dates if d and _aware(d) >= since)
    prev_new_leads = sum(1 for d in lead_dates if d and prev_since <= _aware(d) < since)

    return {
        **summarize(cur),
        "previous": summarize(prev),
        "outcomes": dict(Counter(c.outcome or "in_progress" for c in cur)),
        "calls_per_day": list(per_day.values()),
        "agents": agents_n,
        "running_campaigns": campaigns_n,
        "total_leads": len(lead_dates),
        "new_leads": new_leads,
        "previous_new_leads": prev_new_leads,
        "credits_balance": exact(exact_balance_milli(ctx.org)),
        "unlimited_credits": ctx.org.unlimited_credits,
        "days": days,
    }


@router.get("/{call_id}")
async def get_call(call_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    row = (await db.execute(_joined(ctx.org.id).where(CallLog.id == call_id))).first()
    if not row:
        raise HTTPException(status_code=404, detail="Call not found")
    c, l, a, cp = row
    d = call_to_dict(c, l, a, cp, full=True)
    await _attach_breakdown(db, [d])
    return d


@router.get("/{call_id}/recording")
async def get_recording(call_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    """A short-lived link to the call's audio (status "processing" until the file lands)."""
    from app.services import recordings

    call = await db.get(CallLog, call_id)
    if not call or call.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Call not found")
    if not call.recording_key:
        return {"status": "none", "url": None}
    url = await recordings.playback_url(call.recording_key)
    return {"status": "ready" if url else "processing", "url": url,
            "expires_in": recordings.URL_TTL_SECONDS if url else None}


@router.get("/{call_id}/recording/download")
async def download_recording(call_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    """A short-lived link that downloads the call's audio as an MP3 file."""
    import re

    from app.models.lead import Lead
    from app.services import recordings

    call = await db.get(CallLog, call_id)
    if not call or call.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Call not found")
    if not call.recording_key:
        raise HTTPException(status_code=404, detail="This call has no recording.")
    lead = await db.get(Lead, call.lead_id) if call.lead_id else None
    other = call.from_phone if call.call_type == "inbound" else call.to_phone
    who = (lead.name if lead and lead.name else "") or other or ("browser-test" if call.call_type == "web" else "call")
    when = call.started_at.strftime("%Y-%m-%d_%H%M") if call.started_at else ""
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{who}_{when}").strip("-") + ".mp3"
    url = await recordings.download_url(call.recording_key, filename)
    if not url:
        return {"status": "processing", "url": None}
    return {"status": "ready", "url": url, "filename": filename}


@router.post("/{call_id}/analyze")
async def reanalyze_call(call_id: uuid.UUID, background_tasks: BackgroundTasks,
                         ctx: CtxDep, db: DbDep):
    """Re-run post-call analysis (e.g. after changing the agent's extraction fields)."""
    from app.services.outbound_call import analyze_and_store

    call = await db.get(CallLog, call_id)
    if not call or call.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Call not found")
    background_tasks.add_task(analyze_and_store, str(call_id), True)
    return {"queued": True}


class CallEdit(BaseModel):
    outcome: str | None = None
    summary: str | None = Field(default=None, max_length=4000)


@router.patch("/{call_id}")
async def edit_call(call_id: uuid.UUID, body: CallEdit, ctx: ManagerDep, db: DbDep):
    """Correct a call's result by hand (e.g. a garbled call that is really a follow-up). A manual outcome sticks:
    re-analysis refreshes the summary and details but keeps it."""
    from app.models.call_log import CALL_OUTCOMES
    from app.services.contacts import next_status

    call = await db.get(CallLog, call_id)
    if not call or call.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Call not found")
    if body.outcome is not None:
        if body.outcome not in CALL_OUTCOMES:
            raise HTTPException(status_code=422, detail="Choose a valid outcome.")
        call.outcome = body.outcome
        call.status = {"no_answer": "no_answer", "voicemail": "no_answer", "failed": "failed"}.get(body.outcome, "completed")
        ra = dict(call.response_analysis or {})
        ra["_manual_outcome"] = body.outcome
        if ra.get("version") == 1:
            ra["response"] = body.outcome
        call.response_analysis = ra
        if call.lead_id:
            lead = await db.get(Lead, call.lead_id)
            if lead and lead.org_id == ctx.org.id:
                lead.status = next_status(None, body.outcome) or lead.status
    if body.summary is not None:
        call.summary = body.summary.strip() or call.summary
    await db.commit()
    return {"id": str(call.id), "outcome": call.outcome, "summary": call.summary}
