"""
Campaigns router — contact lists an agent dials through, with concurrency
limits, pause/resume and per-campaign stats.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update

from app.database import AsyncSessionLocal
from app.services.crm.variables import needs_prefill, visible_fields
from app.models.account import Organization
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.services import entitlements, quiet_hours
from app.services.accounts import InsufficientCredits, ensure_can_call
from app.services.outbound_call import CallersResting, LeadBusy, CampaignScheduleClosed
from app.services.auth import Context, CtxDep, DbDep
from app.services.contacts import CsvError, parse_contacts_csv

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/campaigns", tags=["campaigns"])


# ── Schemas ───────────────────────────────────────────────────────────────────


class CallingRules(BaseModel):
    # Calling hours — local "HH:MM" in `timezone`, on the given weekdays (0=Mon … 6=Sun).
    call_window_start: str | None = None
    call_window_end: str | None = None
    call_days: list[int] | None = None
    timezone: str | None = None
    # Automatic retries for unanswered calls.
    max_attempts: int | None = None
    retry_delay_minutes: int | None = None
    # Minutes to wait before each retry, in order; [] = call once. Overrides the two fields above.
    retry_schedule: list[int] | None = None
    local_presence: bool | None = None
    number_rotation_enabled: bool | None = None
    caller_number_pool: list[str] | None = None
    # Warm-up pacing: slow dialing with rest pauses for fresh numbers (None = off).
    warmup_enabled: bool | None = None
    warmup_min_gap_seconds: int | None = Field(default=None, ge=30, le=3600)
    warmup_max_gap_seconds: int | None = Field(default=None, ge=30, le=3600)
    warmup_batch_size: int | None = Field(default=None, ge=1, le=100)
    warmup_rest_seconds: int | None = Field(default=None, ge=60, le=7200)
    retry_caller_policy: str | None = Field(default=None, pattern="^(same|different)$")
    max_calls_per_number_day: int | None = Field(default=None, ge=5, le=500)
    # Contacts with several numbers: try each in order before the next retry.
    try_other_numbers: bool | None = None
    rounds_per_number: int | None = Field(default=None, ge=1, le=10)
    number_gap_minutes: int | None = Field(default=None, ge=1, le=1440)
    # Never finishes: new contacts are called as they're added, older ones keep their follow-ups.
    always_on: bool | None = None


class CampaignCreate(CallingRules):
    name: str
    description: str = ""
    icp_description: str = ""
    agent_id: uuid.UUID | None = None
    max_concurrent_calls: int = Field(default=1, ge=1, le=20)
    direction: str = Field(default="outbound", pattern="^(outbound|inbound)$")
    phone_number_id: uuid.UUID | None = None


class CampaignUpdate(CallingRules):
    name: str | None = None
    description: str | None = None
    agent_id: uuid.UUID | None = None
    max_concurrent_calls: int | None = Field(default=None, ge=1, le=20)
    phone_number_id: uuid.UUID | None = None


async def _check_number(db, ctx, number_id: uuid.UUID | None) -> None:
    """Inbound campaigns answer one of the account's own numbers."""
    from app.models.billing import PhoneNumber

    if number_id is None:
        raise HTTPException(status_code=400, detail="Inbound campaigns need your own phone number — get one under Phone numbers first.")
    row = await db.get(PhoneNumber, number_id)
    if not row or row.org_id != ctx.org.id or row.status != "active":
        raise HTTPException(status_code=404, detail="Phone number not found")


class LeadImport(BaseModel):
    # Raw CSV text. Needs a phone column; name/company/email/role are recognised,
    # every other column is stored as a custom field usable as {{column}} in prompts.
    csv: str


class CallSelectedRequest(BaseModel):
    lead_ids: list[uuid.UUID]


# ── Calling rules ─────────────────────────────────────────────────────────────

DEFAULT_WINDOW_START = "09:00"
DEFAULT_WINDOW_END = "17:00"
DEFAULT_CALL_DAYS = [0, 1, 2, 3, 4]  # Mon–Fri
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_MAX_ATTEMPTS = 1
DEFAULT_RETRY_DELAY = 60
MAX_ATTEMPTS_LIMIT = 5
MAX_SCHEDULE_RETRIES = 10
MAX_SCHEDULE_WAIT = 14 * 24 * 60

# Lead outcomes that mean "nobody picked up" — worth another try.
RETRY_STATUSES = ("no_answer", "voicemail", "screened", "failed")

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _parse_hhmm(value: str) -> time:
    m = _HHMM.match(value or "")
    if not m:
        raise ValueError(value)
    return time(int(m.group(1)), int(m.group(2)))


def _tz(name: str | None) -> ZoneInfo:
    return ZoneInfo(name or DEFAULT_TIMEZONE)


def calling_rules(c) -> dict:
    """The campaign's effective calling rules, with NULL fields filled by defaults."""
    days = c.call_days if c.call_days else DEFAULT_CALL_DAYS
    return {
        "call_window_start": c.call_window_start or DEFAULT_WINDOW_START,
        "call_window_end": c.call_window_end or DEFAULT_WINDOW_END,
        "call_days": sorted({int(d) for d in days}),
        "timezone": c.timezone or DEFAULT_TIMEZONE,
        "max_attempts": c.max_attempts or DEFAULT_MAX_ATTEMPTS,
        "retry_delay_minutes": c.retry_delay_minutes or DEFAULT_RETRY_DELAY,
        "retry_schedule": retry_waits(c),
        "local_presence": bool(getattr(c, "local_presence", False)),
        "number_rotation_enabled": bool(getattr(c, "number_rotation_enabled", False)),
        "caller_number_pool": list(getattr(c, "caller_number_pool", None) or []),
        "warmup_enabled": bool(getattr(c, "warmup_enabled", None)),
        "warmup_min_gap_seconds": getattr(c, "warmup_min_gap_seconds", None) or 180,
        "warmup_max_gap_seconds": getattr(c, "warmup_max_gap_seconds", None) or 300,
        "warmup_batch_size": getattr(c, "warmup_batch_size", None) or 10,
        "warmup_rest_seconds": getattr(c, "warmup_rest_seconds", None) or 900,
        "retry_caller_policy": getattr(c, "retry_caller_policy", None) or "same",
        "max_calls_per_number_day": getattr(c, "max_calls_per_number_day", None) or 75,
        "try_other_numbers": bool(getattr(c, "try_other_numbers", None)),
        "rounds_per_number": getattr(c, "rounds_per_number", None) or 2,
        "number_gap_minutes": getattr(c, "number_gap_minutes", None) or 10,
    }


def retry_waits(c) -> list[int]:
    """Minutes to wait before each retry, in order (one entry per retry)."""
    if c.retry_schedule is not None:
        return [int(m) for m in c.retry_schedule]
    return [c.retry_delay_minutes or DEFAULT_RETRY_DELAY] * ((c.max_attempts or DEFAULT_MAX_ATTEMPTS) - 1)


def _window(c) -> tuple[time, time, list[int], ZoneInfo]:
    r = calling_rules(c)
    try:
        start, end = _parse_hhmm(r["call_window_start"]), _parse_hhmm(r["call_window_end"])
    except ValueError:
        start, end = _parse_hhmm(DEFAULT_WINDOW_START), _parse_hhmm(DEFAULT_WINDOW_END)
    return start, end, r["call_days"], _tz(r["timezone"])


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# Holiday pauses: outbound campaigns of these accounts place no calls from start to end (local time in the
# campaign's zone) and pick up again on their own afterwards. Calls coming in are never affected.
HOLIDAY_PAUSES: list[dict] = []  # none: outbound calling is never blocked for holidays (Thanksgiving 2026 pause lifted)


def holiday_pause_end(campaign, now_utc: datetime) -> datetime | None:
    """When the holiday pause covering `now_utc` ends (UTC), or None when the campaign isn't paused for one."""
    org = str(getattr(campaign, "org_id", "") or "")
    if not org:
        return None
    try:
        tz = _window(campaign)[3]
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local = _aware(now_utc).astimezone(tz)
    for pause in HOLIDAY_PAUSES:
        if org not in pause["orgs"]:
            continue
        start = datetime.fromisoformat(pause["start"]).replace(tzinfo=tz)
        end = datetime.fromisoformat(pause["end"]).replace(tzinfo=tz)
        if start <= local < end:
            return end.astimezone(timezone.utc)
    return None


def within_calling_hours(campaign, now_utc: datetime) -> bool:
    """True if `now_utc` falls inside the campaign's calling window (in its own time zone)."""
    try:
        start, end, days, tz = _window(campaign)
    except (ZoneInfoNotFoundError, ValueError):
        return False  # Invalid saved zones must never silently dial in a different zone.
    if holiday_pause_end(campaign, now_utc):
        return False
    local = _aware(now_utc).astimezone(tz)
    return local.weekday() in days and start <= local.time().replace(tzinfo=None) < end


def next_window_start(campaign, now_utc: datetime) -> datetime | None:
    """
    When the queue may next dial, in UTC: `now_utc` itself if already inside the
    window, otherwise the start of the next allowed window. None if no day is allowed.
    """
    now_utc = _aware(now_utc)
    if (paused_until := holiday_pause_end(campaign, now_utc)) is not None:
        return next_window_start(campaign, paused_until)  # resume at the first calling hour after the pause
    if within_calling_hours(campaign, now_utc):
        return now_utc
    try:
        start, _end, days, tz = _window(campaign)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local = now_utc.astimezone(tz)
    for offset in range(0, 8):
        day: date = local.date() + timedelta(days=offset)
        if day.weekday() not in days:
            continue
        candidate = datetime.combine(day, start, tzinfo=tz)
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    return None


def _validate_rules(data: dict, current: Campaign | None = None) -> None:
    """Check calling-hours / retry fields in a create or update body (HTTP 400 on bad input)."""
    def bad(msg: str):
        raise HTTPException(status_code=400, detail=msg)

    for key in ("call_window_start", "call_window_end"):
        if data.get(key) is not None:
            try:
                _parse_hhmm(data[key])
            except ValueError:
                bad("Calling hours must be times like 09:00 or 17:30.")
    start = data.get("call_window_start") or (current.call_window_start if current else None) or DEFAULT_WINDOW_START
    end = data.get("call_window_end") or (current.call_window_end if current else None) or DEFAULT_WINDOW_END
    if ("call_window_start" in data or "call_window_end" in data) and _parse_hhmm(start) >= _parse_hhmm(end):
        bad("The calling window has to end after it starts.")
    lo = data.get("warmup_min_gap_seconds")
    hi = data.get("warmup_max_gap_seconds")
    if lo is not None and hi is not None and lo > hi:
        bad("Warm-up gap: the minimum can't be larger than the maximum.")
    if data.get("warmup_enabled") and (data.get("max_concurrent_calls") or (current.max_concurrent_calls if current else 1) or 1) > 1:
        bad("Warm-up pacing dials one contact at a time — set concurrency to 1 or turn warm-up off.")
    if data.get("call_days") is not None:
        days = data["call_days"]
        if not days:
            bad("Pick at least one day to call on.")
        if any(d not in range(7) for d in days):
            bad("Calling days must be weekdays 0 (Mon) to 6 (Sun).")
        data["call_days"] = sorted(set(days))
    if data.get("timezone") is not None:
        try:
            ZoneInfo(data["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            bad("Unknown time zone.")
    if data.get("retry_schedule") is not None:
        waits = data["retry_schedule"]
        if len(waits) > MAX_SCHEDULE_RETRIES:
            bad(f"You can schedule up to {MAX_SCHEDULE_RETRIES} retries.")
        if any(not 5 <= m <= MAX_SCHEDULE_WAIT for m in waits):
            bad("Each wait has to be between 5 minutes and 14 days.")
        # The schedule decides the tries; keep the simple fields in step for older readers.
        data["max_attempts"] = len(waits) + 1
        data["retry_delay_minutes"] = waits[0] if waits else (current.retry_delay_minutes if current else None) or DEFAULT_RETRY_DELAY
        return
    if current is not None and ("max_attempts" in data or "retry_delay_minutes" in data):
        data["retry_schedule"] = None  # back to the simple even-spaced retries
    if data.get("max_attempts") is not None and not 1 <= data["max_attempts"] <= MAX_ATTEMPTS_LIMIT:
        bad(f"Tries per contact must be between 1 and {MAX_ATTEMPTS_LIMIT}.")
    if data.get("retry_delay_minutes") is not None and not 5 <= data["retry_delay_minutes"] <= 7 * 24 * 60:
        bad("Wait between tries must be between 5 minutes and 7 days.")


def dial_eligibility(lead, campaign, now_utc: datetime) -> str | None:
    """
    Whether the campaign queue should dial this contact:
      "now"   — dial it now (new, or an unanswered contact whose retry is due)
      "later" — an unanswered contact with a retry still to come
      None    — nothing left to do for it (answered, out of tries, Do-Not-Call…)
    """
    from app.services import lead_phones

    if lead.do_not_call:
        return None
    if getattr(lead, "phone", None) and lead_phones.pick(lead, campaign) is None:
        return None  # every number on file is ruled out (wrong, disconnected, do-not-call)
    if lead.status == "new":
        return "now"
    if lead.status == "wrong_number" and any(p.get("status") == "reached" for p in lead_phones.numbers(lead)):
        return None  # one of their other numbers already reached them: never dial on
    # A wrong number on one of several numbers moves on to the next one when the campaign tries other numbers.
    if lead.status in RETRY_STATUSES or (lead.status == "wrong_number" and lead_phones.sequencing(campaign)
                                         and getattr(lead, "phone", None)):
        # Contacts called before tries were tracked count as one attempt.
        attempts = max(lead.attempts or 0, 1)
        if attempts >= calling_rules(campaign)["max_attempts"] and not (
                getattr(lead, "phone", None) and lead_phones.mid_pass(lead, campaign)):
            return None
        due = lead.next_attempt_at
        if due is None or _aware(due) <= _aware(now_utc):
            return "now"
        return "later"
    return None


def _campaign_to_dict(c: Campaign, pending_retries: int = 0, now: datetime | None = None,
                      leads_dialed: int | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    nxt = next_window_start(c, now)
    return {
        "id": str(c.id),
        "name": c.name,
        "description": c.description,
        "status": c.status,
        "always_on": bool(getattr(c, "always_on", False)),
        "direction": c.direction or "outbound",
        "phone_number_id": str(c.phone_number_id) if c.phone_number_id else None,
        "pause_reason": c.pause_reason if c.status == "paused" else None,
        "icp_description": c.icp_description,
        "agent_id": str(c.agent_id) if c.agent_id else None,
        "max_concurrent_calls": c.max_concurrent_calls or 1,
        **calling_rules(c),
        "within_calling_hours": within_calling_hours(c, now),
        "next_window_at": nxt.isoformat() if nxt else None,
        "pending_retries": pending_retries,
        "total_targets": c.total_targets,
        "total_dialed": c.total_dialed,
        # Contacts called at least once: progress counts people, not dials (retries and extra numbers).
        "leads_dialed": leads_dialed if leads_dialed is not None else c.total_dialed,
        "total_qualified": c.total_qualified,
        "total_booked": c.total_booked,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


async def _pending_retries(db, campaign_ids: list[uuid.UUID]) -> dict:
    """Contacts per campaign that didn't pick up and still have a try left."""
    if not campaign_ids:
        return {}
    rows = await db.execute(
        select(Lead.campaign_id, func.count())
        .join(Campaign, Campaign.id == Lead.campaign_id)
        .where(
            Lead.campaign_id.in_(campaign_ids),
            Lead.status.in_(RETRY_STATUSES),
            or_(Lead.do_not_call.is_(None), Lead.do_not_call.is_(False)),
            func.coalesce(Lead.attempts, 1) < func.coalesce(Campaign.max_attempts, DEFAULT_MAX_ATTEMPTS),
        )
        .group_by(Lead.campaign_id)
    )
    return dict(rows.all())


async def _leads_dialed(db, campaign_ids: list[uuid.UUID]) -> dict:
    if not campaign_ids:
        return {}
    rows = await db.execute(select(Lead.campaign_id, func.count()).where(
        Lead.campaign_id.in_(campaign_ids), Lead.last_called_at.is_not(None)).group_by(Lead.campaign_id))
    return dict(rows.all())


async def _campaign_out(db, c: Campaign) -> dict:
    return _campaign_to_dict(c, (await _pending_retries(db, [c.id])).get(c.id, 0),
                             leads_dialed=(await _leads_dialed(db, [c.id])).get(c.id, 0))


async def _get_campaign(db, ctx: Context, campaign_id: uuid.UUID) -> Campaign:
    campaign = await db.get(Campaign, campaign_id)
    if not campaign or campaign.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


async def _validate_number_rotation(db, org_id, data, current=None, direction="outbound"):
    from app.services.telephony import outbound_numbers
    if data.get("local_presence") and "number_rotation_enabled" not in data:
        data["number_rotation_enabled"] = True
    if data.get("number_rotation_enabled") is False:
        data["local_presence"] = False
    enabled = data.get("number_rotation_enabled", bool(getattr(current, "number_rotation_enabled", False)))
    pool = data.get("caller_number_pool", getattr(current, "caller_number_pool", None) or [])
    if len(pool) > 100 or len(pool) != len(set(pool)):
        raise HTTPException(status_code=400, detail="Choose up to 100 distinct caller numbers.")
    if enabled and (direction == "inbound" or len(pool) < 2):
        raise HTTPException(status_code=400, detail="Outbound number rotation needs at least two selected numbers.")
    if pool and (enabled or list(pool) != list(getattr(current, "caller_number_pool", None) or [])):
        owned = {number.number for number in await outbound_numbers(db, org_id)}
        if any(number not in owned for number in pool):
            raise HTTPException(status_code=400, detail="Every selected caller number must be active on this account.")
    # Start at A whenever a pool is changed; the cursor itself is never client-editable.
    if "caller_number_pool" in data and list(pool) != list(getattr(current, "caller_number_pool", None) or []):
        data["caller_rotation_cursor"] = 0


async def _check_agent(db, ctx: Context, agent_id: uuid.UUID | None) -> None:
    if agent_id is not None:
        agent = await db.get(Agent, agent_id)
        if not agent or agent.org_id != ctx.org.id:
            raise HTTPException(status_code=404, detail="Agent not found")


# ── Routes ────────────────────────────────────────────────────────────────────


@router.get("/")
async def list_campaigns(
    ctx: CtxDep,
    db: DbDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    stmt = (
        select(Campaign)
        .where(Campaign.org_id == ctx.org.id)
        .order_by(Campaign.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(stmt)
    campaigns = result.scalars().all()
    pending = await _pending_retries(db, [c.id for c in campaigns])
    dialed = await _leads_dialed(db, [c.id for c in campaigns])
    now = datetime.now(timezone.utc)
    return {"campaigns": [_campaign_to_dict(c, pending.get(c.id, 0), now, dialed.get(c.id, 0)) for c in campaigns]}


@router.get("/{campaign_id}")
async def get_campaign(
    campaign_id: uuid.UUID,
    ctx: CtxDep,
    db: DbDep,
):
    campaign = await _get_campaign(db, ctx, campaign_id)
    return await _campaign_out(db, campaign)


@router.get("/{campaign_id}/forecast")
async def campaign_forecast(campaign_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    """Read-only next-call/redial eligibility from saved rules and actual contact state."""
    from app.services.campaign_forecast import forecast
    campaign = await _get_campaign(db, ctx, campaign_id)
    return await forecast(db, campaign, ctx.org)


# ── Always-on follow-up plan from plain words ────────────────────────────────

DEFAULT_PLAN = {"retry_schedule": [240, 1200, 1440, 2880, 2880, 4320], "call_window_start": "09:00",
                "call_window_end": "19:00", "call_days": [0, 1, 2, 3, 4, 5], "retry_caller_policy": "different"}

_PLAN_PROMPT = """Turn a user's description of how an AI phone agent should follow up with each lead into settings.
Return JSON only: {"retry_schedule": [minutes], "call_window_start": "HH:MM", "call_window_end": "HH:MM",
"call_days": [0-6, 0=Mon], "retry_caller_policy": "same" or "different"}.
retry_schedule = the wait in minutes before EACH follow-up call after the first one (the first call happens as soon as
the lead is added). Example: "call right away, again 4 hours later, then once a day for 3 days" -> [240, 1200, 1440, 1440].
"Twice a day" means roughly 6-8 hours apart within calling hours. Leave out anything not mentioned (defaults apply).
Use "different" when they mention different/rotating numbers, else leave it out. At most 30 follow-ups."""


class PlanIn(BaseModel):
    text: str = Field(default="", max_length=2000)


def _hhmm_ok(v) -> bool:
    try:
        _parse_hhmm(str(v))
        return True
    except ValueError:
        return False


def _clean_plan(raw: dict) -> dict:
    plan = dict(DEFAULT_PLAN)
    sched = raw.get("retry_schedule")
    if isinstance(sched, list):
        mins = [int(m) for m in sched if isinstance(m, (int, float)) and m > 0][:30]
        if mins:
            plan["retry_schedule"] = [max(5, min(43200, m)) for m in mins]
    a, b = raw.get("call_window_start"), raw.get("call_window_end")
    if _hhmm_ok(a) and _hhmm_ok(b) and _parse_hhmm(str(a)) < _parse_hhmm(str(b)):
        plan["call_window_start"], plan["call_window_end"] = str(a), str(b)
    days = raw.get("call_days")
    if isinstance(days, list):
        days = sorted({int(d) for d in days if isinstance(d, (int, float)) and 0 <= d <= 6})
        if days:
            plan["call_days"] = days
    if raw.get("retry_caller_policy") in ("same", "different"):
        plan["retry_caller_policy"] = raw["retry_caller_policy"]
    return plan


def _gap(m: int) -> str:
    if m < 60:
        return f"{m} min"
    if m < 1440:
        h = round(m / 60, 1)
        return f"{h:g} hour{'s' if h != 1 else ''}"
    d = round(m / 1440, 1)
    return f"{d:g} day{'s' if d != 1 else ''}"


def describe_plan(plan: dict) -> list[str]:
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    cd = plan["call_days"]
    when = ("Every day" if len(cd) == 7 else "Mon–Fri" if cd == [0, 1, 2, 3, 4] else
            "Mon–Sat" if cd == [0, 1, 2, 3, 4, 5] else ", ".join(names[d] for d in cd))
    lines = ["Call 1: as soon as the lead is added"]
    lines += [f"Call {i + 2}: {_gap(m)} after the last try" for i, m in enumerate(plan["retry_schedule"])]
    lines.append(f"Calling hours: {when}, {plan['call_window_start']}–{plan['call_window_end']}")
    if plan.get("retry_caller_policy") == "different":
        lines.append("Follow-ups come from a different one of your numbers when you have several")
    lines.append("Stops early for anyone who answers, books, or asks not to be called")
    return lines


@router.post("/plan")
async def plan_follow_ups(body: PlanIn, ctx: CtxDep):
    """Plain words ("call new leads right away, then twice a day for 3 days…") → an always-on follow-up plan."""
    from app.services.llm import _chat

    text = body.text.strip()
    raw, understood = {}, False
    if text:
        for model in ("gpt-4.1", "gpt-4.1-mini"):
            try:
                data = await _chat({"model": model, "temperature": 0, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": _PLAN_PROMPT},
                                                 {"role": "user", "content": text}]}, timeout=20.0)
                import json as _json

                raw = _json.loads(data["choices"][0]["message"]["content"] or "{}")
                understood = isinstance(raw, dict)
                break
            except Exception as exc:  # no key / provider down: the default plan still works
                log.warning("campaign_plan_failed", model=model, error=str(exc)[:200])
    plan = _clean_plan(raw if isinstance(raw, dict) else {})
    return {**plan, "summary": describe_plan(plan), "understood": understood or not text}


@router.post("/", status_code=201)
async def create_campaign(
    body: CampaignCreate,
    ctx: CtxDep,
    db: DbDep,
):
    await _check_agent(db, ctx, body.agent_id)
    if body.direction == "inbound":
        await _check_number(db, ctx, body.phone_number_id)
    rules = body.model_dump(include=set(CallingRules.model_fields), exclude_none=True)
    _validate_rules(rules)
    await _validate_number_rotation(db, ctx.org.id, rules, direction=body.direction)
    await entitlements.check_concurrency(db, ctx.org, body.max_concurrent_calls)
    campaign = Campaign(
        direction=body.direction,
        phone_number_id=body.phone_number_id if body.direction == "inbound" else None,
        id=uuid.uuid4(),
        org_id=ctx.org.id,
        name=body.name,
        description=body.description,
        icp_description=body.icp_description,
        agent_id=body.agent_id,
        max_concurrent_calls=body.max_concurrent_calls,
        status="draft",
        **rules,
    )
    db.add(campaign)
    await db.commit()
    log.info("campaign_created", campaign_id=str(campaign.id), name=campaign.name)
    if body.direction == "inbound" and campaign.agent_id:
        # Inbound goes live right away — there's no list to prepare, and forgetting "Go live" means missed calls.
        from app.services.inbound import InboundError, activate

        try:
            agent = await db.get(Agent, campaign.agent_id)
            await entitlements.check_agent_can_call(db, ctx.org, agent)
            await activate(db, campaign)
            campaign.status = "running"
            await db.commit()
        except (InboundError, Exception) as exc:
            await db.rollback()
            log.warning("inbound_autolive_failed", campaign_id=str(campaign.id), error=str(exc)[:200])
            campaign = await db.get(Campaign, campaign.id)
    return _campaign_to_dict(campaign)


@router.patch("/{campaign_id}")
async def update_campaign(
    campaign_id: uuid.UUID,
    body: CampaignUpdate,
    ctx: CtxDep,
    db: DbDep,
):
    campaign = await _get_campaign(db, ctx, campaign_id)
    await _check_agent(db, ctx, body.agent_id)
    data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if "phone_number_id" in data:
        if (campaign.direction or "outbound") != "inbound":
            data.pop("phone_number_id")
        else:
            await _check_number(db, ctx, data["phone_number_id"])
    _validate_rules(data, campaign)
    await _validate_number_rotation(db, ctx.org.id, data, campaign, campaign.direction or "outbound")
    if data.get("max_concurrent_calls") and data["max_concurrent_calls"] > (campaign.max_concurrent_calls or 1):
        await entitlements.check_concurrency(db, ctx.org, data["max_concurrent_calls"])
    relink = (campaign.direction == "inbound" and campaign.status == "running"
              and ("agent_id" in data or "phone_number_id" in data))
    if relink:
        from app.services.inbound import deactivate

        await deactivate(db, campaign)
    for key, value in data.items():
        setattr(campaign, key, value)
    if relink:
        from app.services.inbound import InboundError, activate

        try:
            await activate(db, campaign)
        except InboundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    campaign.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return await _campaign_out(db, campaign)


@router.delete("/{campaign_id}", status_code=204)
async def delete_campaign(
    campaign_id: uuid.UUID,
    ctx: CtxDep,
    db: DbDep,
):
    campaign = await _get_campaign(db, ctx, campaign_id)
    # Its contacts stay in the CRM, just no longer in this campaign.
    await db.execute(update(Lead).where(Lead.campaign_id == campaign_id).values(campaign_id=None))
    from app.services.inbound import deactivate

    await deactivate(db, campaign)
    await db.delete(campaign)
    await db.commit()


@router.post("/{campaign_id}/leads/import", status_code=201)
async def import_leads(
    campaign_id: uuid.UUID,
    body: LeadImport,
    ctx: CtxDep,
    db: DbDep,
):
    """Import contacts into this campaign from CSV text (header row required)."""
    campaign = await _get_campaign(db, ctx, campaign_id)
    try:
        rows, skipped = parse_contacts_csv(body.csv)
    except CsvError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    for row in rows:
        db.add(Lead(id=uuid.uuid4(), org_id=ctx.org.id, campaign_id=campaign_id,
                    intent_source="csv", status="new", **row))
    campaign.total_targets = (campaign.total_targets or 0) + len(rows)
    campaign.updated_at = datetime.now(timezone.utc)
    await db.commit()
    if rows:
        await wake_for_new_leads([campaign_id])
    log.info("leads_imported", campaign_id=str(campaign_id), created=len(rows), skipped=skipped)
    return {"created": len(rows), "skipped": skipped}


def _ensure_can_dial(campaign: Campaign, org: Organization) -> None:
    from app.config import settings

    if not campaign.agent_id:
        raise HTTPException(status_code=400, detail="Pick an agent for this campaign first.")
    if not settings.phone_ready:
        raise HTTPException(
            status_code=400,
            detail="Calling isn't available on your account right now — message us in the chat and we'll get it sorted.",
        )
    try:
        ensure_can_call(org)
    except InsufficientCredits as exc:
        raise HTTPException(status_code=402, detail=str(exc))


@router.post("/{campaign_id}/start")
async def start_campaign(
    campaign_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    ctx: CtxDep,
    db: DbDep,
):
    """
    Start a campaign:
    1. Set status = running
    2. Enqueue all 'new' leads in background asyncio task
    """
    campaign = await _get_campaign(db, ctx, campaign_id)
    if campaign.status not in ("draft", "paused"):
        raise HTTPException(
            status_code=400,
            detail=f"Campaign is {campaign.status}, cannot start",
        )
    if campaign.agent_id:
        agent = await db.get(Agent, campaign.agent_id)
        if agent is not None:
            await entitlements.check_agent_can_call(db, ctx.org, agent)
    if (campaign.direction or "outbound") == "inbound":
        # Inbound: go live — the number's calls are answered by the campaign's agent.
        from app.services.inbound import InboundError, activate

        try:
            await activate(db, campaign)
        except InboundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            log.error("inbound_activate_failed", campaign_id=str(campaign_id), error=str(exc))
            raise HTTPException(status_code=502, detail="Couldn't connect the number to the agent. Try again in a minute.") from exc
        campaign.status = "running"
        campaign.pause_reason = None
        campaign.updated_at = datetime.now(timezone.utc)
        await db.commit()
        return {"message": "Answering calls", "campaign": await _campaign_out(db, campaign)}

    _ensure_can_dial(campaign, ctx.org)

    campaign.status = "running"
    campaign.pause_reason = None
    campaign.updated_at = datetime.now(timezone.utc)
    await db.commit()

    # Kick off background call queue (asyncio, no Celery)
    ensure_queue(str(campaign_id))

    log.info("campaign_started", campaign_id=str(campaign_id))
    return {"message": "Campaign started", "campaign": await _campaign_out(db, campaign)}


@router.post("/{campaign_id}/pause")
async def pause_campaign(
    campaign_id: uuid.UUID,
    ctx: CtxDep,
    db: DbDep,
):
    campaign = await _get_campaign(db, ctx, campaign_id)

    campaign.status = "paused"
    campaign.pause_reason = None
    campaign.updated_at = datetime.now(timezone.utc)
    if (campaign.direction or "outbound") == "inbound":
        from app.services.inbound import deactivate

        await deactivate(db, campaign)
    await db.commit()
    return {"message": "Campaign paused", "campaign": await _campaign_out(db, campaign)}


@router.post("/{campaign_id}/cancel")
async def cancel_campaign(
    campaign_id: uuid.UUID,
    ctx: CtxDep,
    db: DbDep,
):
    campaign = await _get_campaign(db, ctx, campaign_id)

    campaign.status = "cancelled"
    campaign.updated_at = datetime.now(timezone.utc)
    from app.services.inbound import deactivate

    await deactivate(db, campaign)
    await db.commit()
    return {"message": "Campaign cancelled", "campaign": await _campaign_out(db, campaign)}


@router.get("/{campaign_id}/leads")
async def list_campaign_leads(
    campaign_id: uuid.UUID,
    ctx: CtxDep,
    db: DbDep,
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    await _get_campaign(db, ctx, campaign_id)

    stmt = select(Lead).where(Lead.campaign_id == campaign_id)
    if status:
        stmt = stmt.where(Lead.status == status)
    stmt = stmt.order_by(Lead.created_at.desc()).offset((page - 1) * page_size).limit(page_size)

    leads_result = await db.execute(stmt)
    leads = leads_result.scalars().all()
    # Tiny result tags: voicemails left/reached and whether we ever talked to the person.
    live = {"meeting_booked", "qualified", "not_qualified", "interested", "not_interested", "callback",
            "transferred", "completed", "do_not_call"}
    tags: dict = {l.id: {"voicemails": 0, "verified": False, "wrong_number": False} for l in leads}
    if leads:
        for lead_id, outcome in (await db.execute(select(CallLog.lead_id, CallLog.outcome).where(
                CallLog.lead_id.in_(list(tags))))).all():
            t = tags[lead_id]
            t["voicemails"] += outcome == "voicemail"
            t["verified"] = t["verified"] or outcome in live
            t["wrong_number"] = t["wrong_number"] or outcome == "wrong_number"

    # Whole-list numbers (the page itself holds at most page_size contacts).
    total = (await db.execute(select(func.count()).select_from(Lead).where(Lead.campaign_id == campaign_id))).scalar_one()
    status_counts = dict((await db.execute(
        select(Lead.status, func.count()).where(
            Lead.campaign_id == campaign_id, or_(Lead.do_not_call.is_(None), Lead.do_not_call.is_(False)))
        .group_by(Lead.status))).all())
    return {
        "campaign_id": str(campaign_id),
        "total": total,
        "status_counts": status_counts,
        "leads": [
            {
                "id": str(l.id),
                "name": l.name,
                "company": l.company,
                "phone": l.phone,
                "email": l.email,
                "role": l.role,
                "status": l.status,
                "qualification_score": l.qualification_score,
                "notes": l.notes,
                "custom_fields": visible_fields(l.custom_fields),
                "fields_pending": needs_prefill(l),
                **tags[l.id],
                "do_not_call": bool(l.do_not_call),
                "attempts": l.attempts or 0,
                "next_attempt_at": _aware(l.next_attempt_at).isoformat() if l.next_attempt_at else None,
                "last_called_at": _aware(l.last_called_at).isoformat() if l.last_called_at else None,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in leads
        ],
    }


@router.post("/{campaign_id}/crm-fields")
async def fill_crm_fields(campaign_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    """Pull CRM fields for this campaign's CRM contacts that don't have them yet (older Radar campaigns)."""
    from app.models.crm import CrmConnection
    from app.services.crm import sync as crm_sync

    campaign = await _get_campaign(db, ctx, campaign_id)
    agent = await db.get(Agent, campaign.agent_id) if campaign.agent_id else None
    leads = (await db.execute(select(Lead).where(Lead.campaign_id == campaign_id))).scalars().all()
    todo = [l for l in leads if needs_prefill(l)][:200]
    if not agent or not todo:
        return {"filled": 0}
    conns = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == campaign.org_id))).scalars().all()
    filled = 0
    for conn in conns:
        filled += await crm_sync.prefill_fields(conn, agent, [l for l in todo if conn.provider in (l.crm_refs or {})])
    await db.commit()
    return {"filled": filled}


@router.post("/{campaign_id}/call")
async def call_selected_leads(
    campaign_id: uuid.UUID,
    body: CallSelectedRequest,
    background_tasks: BackgroundTasks,
    ctx: CtxDep,
    db: DbDep,
):
    """
    Fire outbound calls for a specific set of selected leads (checkbox
    selection in the UI). Each lead is dialed via LiveKit SIP outbound using
    its own (editable) phone number — no demo override. Leads with no valid
    phone are skipped server-side with an error logged.
    """
    campaign = await _get_campaign(db, ctx, campaign_id)

    if not body.lead_ids:
        raise HTTPException(status_code=400, detail="No leads selected")
    _ensure_can_dial(campaign, ctx.org)

    # Only dial leads that actually belong to this campaign.
    rows = await db.execute(
        select(Lead.id, Lead.do_not_call).where(
            Lead.campaign_id == campaign_id,
            Lead.id.in_(body.lead_ids),
        )
    )
    matched = rows.all()
    if not matched:
        raise HTTPException(status_code=404, detail="No matching leads in this campaign")
    # Contacts on the Do-Not-Call list are never dialed.
    valid_ids = [str(lid) for lid, dnc in matched if not dnc]
    skipped_dnc = len(matched) - len(valid_ids)
    if not valid_ids:
        raise HTTPException(status_code=400, detail="All selected contacts are on your Do-Not-Call list.")

    if campaign.status == "cancelled":
        raise HTTPException(status_code=400, detail="This campaign was cancelled — make a new one to call these contacts.")
    if not within_calling_hours(campaign, datetime.now(timezone.utc)):
        raise HTTPException(status_code=409, detail=f"This campaign is outside its calling hours in {calling_rules(campaign)['timezone']}. Selected contacts were not dialed.")
    # The campaign's own status is left alone: calling a few picked contacts doesn't start the whole list
    # (a "running" campaign is dialed in full, including after a restart).
    background_tasks.add_task(_dispatch_selected, str(campaign_id), valid_ids, campaign.status)
    log.info("call_selected", campaign_id=str(campaign_id), count=len(valid_ids))
    return {"dispatched": len(valid_ids), "lead_ids": valid_ids, "skipped_dnc": skipped_dnc}


async def _dispatch_selected(campaign_id: str, lead_ids: list[str], started_as: str = "running") -> None:
    """Background task: dial each selected lead in turn. Stops if the campaign is paused or cancelled meanwhile."""
    from app.services.outbound_call import outbound_call_service

    campaign_uuid = uuid.UUID(campaign_id)
    keep_going = {started_as, "running", "completed"} - {"cancelled"}
    for lid in lead_ids:
        async with _dial_lock(campaign_id):
            if not await _wait_for_capacity(campaign_uuid, keep_going):
                break
            if not await _dial_selected_one(campaign_uuid, lid, outbound_call_service):
                break
        await asyncio.sleep(2)

    log.info("call_selected_completed", campaign_id=campaign_id, count=len(lead_ids))


async def _dial_selected_one(campaign_uuid: uuid.UUID, lid: str, outbound_call_service) -> bool:
    """Dial one picked contact. Returns False when calling has to stop (out of credits / over the plan)."""
    async with AsyncSessionLocal() as db:
        lead = await db.get(Lead, uuid.UUID(lid))
        if not lead or lead.do_not_call:
            return True
        try:
            campaign = await db.get(Campaign, campaign_uuid)
            if not campaign or not within_calling_hours(campaign, datetime.now(timezone.utc)):
                return False
            _record_attempt(lead, campaign)
            await outbound_call_service.dispatch_call(lead, db)
            if campaign:
                campaign.total_dialed += 1
                campaign.updated_at = datetime.now(timezone.utc)
                await db.commit()
        except InsufficientCredits as exc:
            await _pause_for_credits(campaign_uuid, str(exc), "plan" if isinstance(exc, entitlements.PlanLimit) else "credits")
            return False
        except CampaignScheduleClosed:
            await db.rollback()
            return False
        except LeadBusy:
            await db.rollback()
        except Exception as exc:
            log.error("call_selected_dispatch_error", lead_id=lid, error=str(exc))
    return True


# One dial at a time per campaign (its queue and any "call selected" batch), so the capacity check and the
# dial it allows can't interleave and exceed the campaign's simultaneous-call limit.
_DIAL_LOCKS: dict[str, asyncio.Lock] = {}


def _dial_lock(campaign_id: str) -> asyncio.Lock:
    return _DIAL_LOCKS.setdefault(campaign_id, asyncio.Lock())


# ── Background call queue processor ──────────────────────────────────────────


_IN_FLIGHT = ("initiated", "ringing", "connected")


async def _pause_for_credits(campaign_uuid: uuid.UUID, reason: str, kind: str = "credits") -> None:
    async with AsyncSessionLocal() as db:
        campaign = await db.get(Campaign, campaign_uuid)
        if campaign and campaign.status == "running":
            campaign.status = "paused"
            campaign.pause_reason = kind  # credits | plan (agent over the plan's limit) | setup (calls failing)
            campaign.updated_at = datetime.now(timezone.utc)
            await db.commit()
    log.warning("campaign_paused_no_credits", campaign_id=str(campaign_uuid), reason=reason)


async def _wait_for_capacity(campaign_uuid: uuid.UUID, keep_going: set[str] | frozenset = frozenset({"running"})) -> bool:
    """
    Block until the campaign has fewer in-flight calls than its concurrency
    limit. Returns False if the campaign stopped running while waiting.
    Calls older than 20 minutes are treated as stale so a lost outcome
    webhook can never wedge the queue.
    """
    from datetime import timedelta

    from app.models.call_log import CallLog

    while True:
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, campaign_uuid)
            if not campaign or campaign.status not in keep_going:
                return False
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=20)
            active = (await db.execute(
                select(func.count()).select_from(CallLog).where(
                    CallLog.campaign_id == campaign_uuid,
                    CallLog.status.in_(_IN_FLIGHT),
                    CallLog.started_at >= cutoff,
                )
            )).scalar_one()
            from app.models.account import Organization
            from app.services import outbound_call as oc
            from app.services.billing import settings_store

            org = await db.get(Organization, campaign.org_id)
            cap = await entitlements.concurrency_cap(db, org) if org else None
            limit = campaign.max_concurrent_calls or 1
            if cap is not None:
                limit = min(limit, cap)  # a plan downgrade lowers running campaigns too
            # An agent's "paused" status is its default until launched, and campaigns dial with it as before.
            pause = min(5.0, oc.carrier_backoff_seconds())
            if not pause and active < limit:
                org_limit = int(await settings_store.get(db, "account_max_concurrent_calls") or 0)
                org_active = (await db.execute(
                    select(func.count()).select_from(CallLog).where(
                        CallLog.org_id == campaign.org_id,
                        CallLog.call_type == "outbound",
                        CallLog.status.in_(_IN_FLIGHT),
                        CallLog.started_at >= cutoff,
                    )
                )).scalar_one() if org_limit else 0
                if not org_limit or org_active < org_limit:
                    return True
        # Sleep outside the session: an open one holds a database connection (and locks SQLite) while it waits.
        await asyncio.sleep(pause or 3)


SAME_NUMBER_MIN_GAP_MINUTES = 15  # never dial the same number again sooner than this


def _record_attempt(lead: Lead, campaign: Campaign, now: datetime | None = None, number: str | None = None) -> None:
    """Count a dial and schedule when a retry would be due if nobody picks up. With "Try other numbers", a pass
    through the contact's numbers is one try: dials inside a pass are `number_gap_minutes` apart, and the retry
    schedule applies once every number has had its rounds."""
    from app.services import lead_phones

    now = now or datetime.now(timezone.utc)
    starts_pass = lead_phones.record_dial(lead, campaign, number or getattr(lead, "phone", None), now)
    if starts_pass or not lead_phones.sequencing(campaign):
        lead.attempts = (lead.attempts or 0) + 1
    lead.last_called_at = now
    if not lead_phones.pass_done(lead, campaign):
        gap = lead_phones.gap_minutes(campaign)
        if lead_phones.pick(lead, campaign) == (number or getattr(lead, "phone", None)):
            # The next dial in this pass is the same number again: never minutes later (that redialed every
            # unanswered number 10 minutes on, invalid ones included).
            gap = max(gap, SAME_NUMBER_MIN_GAP_MINUTES)
        lead.next_attempt_at = now + timedelta(minutes=gap)
        return
    waits = retry_waits(campaign)
    wait = waits[min(lead.attempts, len(waits)) - 1] if waits else calling_rules(campaign)["retry_delay_minutes"]
    lead.next_attempt_at = now + timedelta(minutes=max(wait, SAME_NUMBER_MIN_GAP_MINUTES))


async def _idle(campaign_uuid: uuid.UUID, seconds: float) -> bool:
    """Sleep up to `seconds`, waking early if the campaign is paused or cancelled.
    Returns False if the campaign stopped running."""
    remaining = max(seconds, 1)
    while remaining > 0:
        step = min(5.0, remaining)
        await asyncio.sleep(step)
        remaining -= step
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, campaign_uuid)
            if not campaign or campaign.status != "running":
                return False
    return True


async def _next_lead(db, campaign: Campaign, now: datetime) -> tuple[Lead | None, int, datetime | None]:
    """
    Pick the next contact to dial. Returns (lead to dial now or None,
    number of contacts still waiting on a retry, earliest retry time).

    Of the contacts that may be dialed now, in this order:
      1. one never dialed: everyone on the list is called once first;
      2. one partway through its first pass over its numbers ("try other numbers");
      3. a scheduled retry.
    Oldest first within each. Retries used to go in import order alongside new contacts, so a day's due
    retries (each a fresh pass over every number) used up the numbers' daily caps and new contacts never came
    up: 680 dials reached only 104 of 550 contacts.
    """
    candidates = (await db.execute(
        select(Lead)
        .where(
            Lead.campaign_id == campaign.id,
            Lead.status.in_(("new", "calling", "wrong_number", *RETRY_STATUSES)),
            or_(Lead.do_not_call.is_(None), Lead.do_not_call.is_(False)),
        )
        .order_by(Lead.created_at.asc())
    )).scalars().all()
    from app.services import lead_phones

    waiting, earliest = 0, None
    best: tuple[int, Lead] | None = None
    max_attempts = calling_rules(campaign)["max_attempts"]
    recent = now - timedelta(minutes=20)
    for lead in candidates:
        if lead.status == "calling":
            if lead.last_called_at and _aware(lead.last_called_at) >= recent:
                # A call in progress may still end unanswered and need another try.
                if (max_attempts > 1 and (lead.attempts or 0) < max_attempts) or lead_phones.mid_pass(lead, campaign):
                    waiting += 1
                    due = now + timedelta(seconds=60)
                    earliest = due if earliest is None else min(earliest, due)
                continue
            # Stuck "calling" for 20+ minutes: its call never reported back (e.g. a restart cut it off).
            # Only someone who never picked up gets another try — if they answered, they had a
            # conversation and are never called back.
            from app.models.call_log import CallLog

            answered = (await db.execute(select(func.count()).select_from(CallLog).where(
                CallLog.lead_id == lead.id, CallLog.answered_at.is_not(None)))).scalar_one()
            if answered:
                lead.status = "completed"
                continue
            lead.status = "no_answer"
        state = dial_eligibility(lead, campaign, now)
        if state == "now" and not quiet_hours.ok_to_call(lead_phones.pick(lead, campaign) or lead.phone, now):
            # Inside the campaign's hours but too early or late where this contact lives — try again soon.
            waiting += 1
            due = now + timedelta(minutes=15)
            earliest = due if earliest is None else min(earliest, due)
            continue
        if state == "now":
            rank = _dial_rank(lead, campaign)
            if rank == 0:
                return lead, waiting, earliest
            if best is None or rank < best[0]:
                best = (rank, lead)
            continue
        if state == "later":
            waiting += 1
            due = _aware(lead.next_attempt_at)
            earliest = due if earliest is None else min(earliest, due)
    if best is not None:
        return best[1], waiting, earliest
    return None, waiting, earliest


def _dial_rank(lead, campaign) -> int:
    """0: never dialed, 1: the rest of its first pass over its numbers, 2: a retry (see _next_lead).

    Everyone on the list is called once before anything else. Even a contact's other numbers wait: with "try
    other numbers" (each number twice, 10 minutes apart) every new contact took 4-8 dials before the next one
    came up, and a list of 800 reached about 50 new people a day (River Crossing, Nov 18)."""
    from app.services import lead_phones

    if lead.status == "new" and not (lead.attempts or 0) and lead.last_called_at is None:
        return 0
    if getattr(lead, "phone", None) and (lead.attempts or 0) <= 1 and lead_phones.mid_pass(lead, campaign):
        return 1
    return 2


# One dialer per campaign in this process. Starting a campaign twice (or waking it from an import)
# never runs two dialers side by side.
_QUEUES: dict[str, asyncio.Task] = {}


# Calls placed under warm-up pacing in this process, for batch-rest counting.
_WARMUP_CALLS: dict = {}
# Warm-up with number rotation paces each number on its own: {campaign_id: {number: {"ready": t, "count": n}}}.
# A number rests after its call while the next rested number in the pool dials straight away.
_NUMBER_PACE: dict[str, dict[str, dict]] = {}


def _per_number_pacing(campaign) -> bool:
    return bool(getattr(campaign, "warmup_enabled", None) and getattr(campaign, "number_rotation_enabled", None)
                and len(getattr(campaign, "caller_number_pool", None) or []) >= 2)


def _rest_number(campaign_id: str, campaign, number: str | None) -> None:
    """After `number` places a warm-up call: rest it for the warm-up gap, or the batch rest every N calls."""
    import time
    if not number:
        return
    st = _NUMBER_PACE.setdefault(campaign_id, {}).setdefault(number, {"ready": 0.0, "count": 0})
    st["count"] += 1
    if st["count"] >= (campaign.warmup_batch_size or 10):
        st["count"] = 0
        st["ready"] = time.time() + (campaign.warmup_rest_seconds or 900)
        log.info("warmup_number_rest", campaign_id=campaign_id, number=number, seconds=campaign.warmup_rest_seconds or 900)
    else:
        st["ready"] = time.time() + _warmup_gap(campaign)


def _pacing_blocked(campaign_id: str) -> tuple[frozenset, float | None]:
    """Numbers still resting, and the soonest time one is free again."""
    import time
    now = time.time()
    resting = {n: st["ready"] for n, st in _NUMBER_PACE.get(campaign_id, {}).items() if st["ready"] > now}
    return frozenset(resting), (min(resting.values()) if resting else None)


# Set while this instance is being replaced by a deploy: it places no new calls (the new instance dials),
# and only lets its calls in progress finish.
_QUIESCED = {"on": False}


def quiesce_dialers() -> int:
    """Stop every dialer in this process without touching the campaigns themselves. Returns how many stopped."""
    _QUIESCED["on"] = True
    tasks = [t for t in _QUEUES.values() if not t.done()]
    for t in tasks:
        t.cancel()
    return len(tasks)


async def wake_for_new_leads(campaign_ids) -> None:
    """Contacts were just added: a finished outbound campaign picks back up and calls them, and a running one
    (always-on included) has its dialer making sure it's going. Paused/draft campaigns are left alone."""
    for cid in {c for c in campaign_ids if c}:
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, uuid.UUID(str(cid)))
            if not campaign or (campaign.direction or "outbound") == "inbound":
                continue
            if campaign.status == "completed":
                campaign.status = "running"
                campaign.updated_at = datetime.now(timezone.utc)
                await db.commit()
                log.info("campaign_reopened_for_new_leads", campaign_id=str(cid))
            if campaign.status == "running":
                ensure_queue(str(cid))


def ensure_queue(campaign_id: str) -> bool:
    """Start the campaign's dialer unless one is already running. Returns True if it started one."""
    if _QUIESCED["on"]:
        return False
    task = _QUEUES.get(campaign_id)
    if task is not None and not task.done():
        return False
    task = asyncio.create_task(_process_call_queue(campaign_id))
    _QUEUES[campaign_id] = task
    task.add_done_callback(lambda t, cid=campaign_id: _QUEUES.pop(cid, None) if _QUEUES.get(cid) is t else None)
    return True


async def resume_running_campaigns() -> int:
    """After a restart: pick every running outbound campaign back up (dialers live in memory and die
    with the process, which used to leave campaigns "Running" with nothing dialing and no redials)."""
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(select(Campaign.id).where(
            Campaign.status == "running",
            or_(Campaign.direction.is_(None), Campaign.direction != "inbound"),
        ))).scalars().all()
    started = sum(ensure_queue(str(cid)) for cid in ids)
    log.info("campaigns_resumed", count=started)
    return started


def _warmup_gap(campaign) -> float:
    """Seconds to wait after a call when warm-up pacing is on: a random gap inside
    the campaign's min/max (default 180-300s), so a fresh number dials like a careful
    human instead of a dialer burst. 0 when warm-up is off."""
    if not getattr(campaign, "warmup_enabled", None):
        return 0
    import random
    lo = campaign.warmup_min_gap_seconds or 180
    hi = max(lo, campaign.warmup_max_gap_seconds or 300)
    return float(random.randint(lo, hi))


async def _warmup_wait(campaign_id, seconds: float) -> bool:
    """A long pause that still honours pause/stop (wakes every _IDLE_POLL to check).
    Returns False when the campaign should halt."""
    return await _idle(campaign_id, seconds)


async def _process_call_queue(campaign_id: str) -> None:
    """
    Background asyncio task: dial this campaign's contacts one after another,
    inside its calling hours and within its concurrency limit. Contacts that
    don't pick up are retried after the campaign's delay until they run out of
    tries; Do-Not-Call contacts are skipped. Respects pause/cancel throughout and
    marks the campaign completed only once nothing is left to dial now or later.
    """
    from app.services.outbound_call import outbound_call_service

    log.info("call_queue_started", campaign_id=campaign_id)
    campaign_uuid = uuid.UUID(campaign_id)
    errors_in_a_row = 0

    while True:
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, campaign_uuid)
            if not campaign or campaign.status != "running":
                log.info("call_queue_halted", campaign_id=campaign_id,
                         reason=campaign.status if campaign else "not_found")
                return
            now = datetime.now(timezone.utc)
            in_hours = within_calling_hours(campaign, now)
            nxt = None if in_hours else next_window_start(campaign, now)

        if not in_hours:
            # Outside calling hours: wait (still honouring pause/cancel) instead of finishing.
            wait = (nxt - now).total_seconds() if nxt else 60
            if not await _idle(campaign_uuid, min(max(wait, 1), 60)):
                log.info("call_queue_halted", campaign_id=campaign_id)
                return
            continue

        wait = 0
        async with _dial_lock(campaign_id):
            # Respect pause/cancel and the concurrency limit before each call.
            if not await _wait_for_capacity(campaign_uuid):
                log.info("call_queue_halted", campaign_id=campaign_id)
                return

            async with AsyncSessionLocal() as db:
                campaign = await db.get(Campaign, campaign_uuid)
                if not campaign or campaign.status != "running":
                    log.info("call_queue_halted", campaign_id=campaign_id,
                             reason=campaign.status if campaign else "not_found")
                    return
                now = datetime.now(timezone.utc)
                if not within_calling_hours(campaign, now):
                    continue  # the window closed while we waited for a free line — wait at the top
                lead, waiting, earliest = await _next_lead(db, campaign, now)

                if lead is None:
                    if not waiting and campaign.always_on:
                        wait = 60  # always-on: nothing due right now; look again for new contacts in a minute
                    elif not waiting:
                        campaign.status = "completed"
                        campaign.updated_at = now
                        await db.commit()
                        log.info("call_queue_completed", campaign_id=campaign_id)
                        return
                    else:
                        wait = (earliest - now).total_seconds() if earliest else 60
                        if campaign.always_on:
                            wait = min(wait, 60)  # new contacts don't wait behind a far-off redial
                else:
                    wait = 0
                    lead_id, prev_attempts = lead.id, lead.attempts or 0
                    from app.services import lead_phones

                    number = lead_phones.pick(lead, campaign) or lead.phone
                    per_number = _per_number_pacing(campaign)
                    from app.services import number_health

                    blocked, free_at = _pacing_blocked(campaign_id) if per_number else (frozenset(), None)
                    # Read by the caller-ID pick during this dispatch (this dialer task only); reset every call.
                    number_health.pacing_blocked.set(blocked)
                    from app.models.account import Organization
                    from app.services import suppression

                    blocked_by = await suppression.dial_block(db, await db.get(Organization, campaign.org_id), lead, number)
                    if blocked_by:
                        # Do-not-call somewhere in the account, or out of calls under the account's per-contact cap:
                        # this contact is done in every campaign (no dial, no retry).
                        if blocked_by == "cap":
                            lead.attempts = max(lead.attempts or 0, calling_rules(campaign)["max_attempts"])
                            lead.next_attempt_at = None
                            for p in (lead.phones or []):
                                if isinstance(p, dict):
                                    p["round"] = lead_phones.rounds(campaign)
                            lead.phones = [dict(p) for p in (lead.phones or [])] or lead.phones
                        log.info("dial_blocked", campaign_id=campaign_id, lead_id=str(lead.id), reason=blocked_by)
                        await db.commit()
                        continue
                    try:
                        _record_attempt(lead, campaign, now, number)
                        call_log = await outbound_call_service.dispatch_call(lead, db, to_phone=number)
                        campaign.total_dialed += 1
                        campaign.updated_at = datetime.now(timezone.utc)
                        await db.commit()
                        errors_in_a_row = 0
                        if per_number:
                            _rest_number(campaign_id, campaign, getattr(call_log, "from_phone", None))
                    except CallersResting as exc:
                        await db.rollback()  # no number may dial right now; this contact wasn't attempted
                        import time as _t
                        soonest = min(x for x in (exc.retry_at.timestamp(), free_at) if x is not None)
                        wait = max(1.0, soonest - _t.time())
                        log.info("call_queue_callers_resting", campaign_id=campaign_id, seconds=round(wait), reason=str(exc))
                    except InsufficientCredits as exc:
                        await _pause_for_credits(campaign_uuid, str(exc), "plan" if isinstance(exc, entitlements.PlanLimit) else "credits")
                        return
                    except CampaignScheduleClosed:
                        await db.rollback()  # A closed/changed schedule is a wait, never a failed attempt.
                        wait = 1
                    except LeadBusy:
                        await db.rollback()  # already on a call from somewhere else; their result decides what's next
                    except Exception as exc:
                        log.error("call_queue_dispatch_error", lead_id=str(lead.id), error=str(exc))
                        if not isinstance(exc, ValueError):  # a bad number is that contact's problem; anything else isn't
                            errors_in_a_row += 1
                            if errors_in_a_row >= 3:
                                # Calls can't be placed at all right now (an outage or setup problem). Pause instead
                                # of burning through the whole list; Resume picks it back up.
                                await db.rollback()
                                await _pause_for_credits(campaign_uuid, str(exc), "setup")
                                return
                        await db.rollback()
                        # Count the failed try so a contact that can't be dialed
                        # (bad number, setup error) isn't redialed in a tight loop.
                        fresh = await db.get(Lead, lead_id)
                        campaign = await db.get(Campaign, campaign_uuid)
                        if fresh and campaign:
                            await db.refresh(fresh)
                            if (fresh.attempts or 0) == prev_attempts:
                                _record_attempt(fresh, campaign, number=number)
                            if isinstance(exc, ValueError):
                                lead_phones.mark(fresh, number, "disconnected")  # a number that can't be dialed
                            if fresh.status in ("new", "calling"):
                                fresh.status = "failed"
                            await db.commit()

        if wait:
            # Retries are pending but none is due yet — wait for the earliest.
            if not await _idle(campaign_uuid, min(max(wait, 1), 60)):
                log.info("call_queue_halted", campaign_id=campaign_id)
                return
        else:
            # Between calls: warm-up pacing waits minutes (with batch rests) instead of
            # the usual brief SIP-saturation gap. Both still honour pause/stop.
            # With a rotation pool, each number rests on its own (see _rest_number), so the
            # next rested number dials right away instead of the whole campaign waiting.
            if _per_number_pacing(campaign):
                await asyncio.sleep(2)
            elif getattr(campaign, "warmup_enabled", None):
                _WARMUP_CALLS[campaign_id] = _WARMUP_CALLS.get(campaign_id, 0) + 1
                batch = campaign.warmup_batch_size or 10
                if _WARMUP_CALLS[campaign_id] >= batch:
                    _WARMUP_CALLS[campaign_id] = 0
                    rest = campaign.warmup_rest_seconds or 900
                    log.info("warmup_rest", campaign_id=campaign_id, seconds=rest,
                             batch=batch)
                    if not await _warmup_wait(campaign_uuid, rest):
                        return
                gap = _warmup_gap(campaign)
                if gap:
                    if not await _warmup_wait(campaign_uuid, gap):
                        return
                    continue  # re-check pause/hours after the pause
            else:
                # Brief delay between calls to avoid SIP trunk saturation
                await asyncio.sleep(2)
