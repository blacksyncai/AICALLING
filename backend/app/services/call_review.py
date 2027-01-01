"""Nightly call review: scan stored transcripts for failure patterns. Reads only; no calls, no AI spend.

Each finding names the call, the agent and the line that shows it, so the report is a to-do list of calls to
listen to and fix. Runs once a night and keeps the latest report; admins can also run it for any window.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import structlog
from sqlalchemy import select

log = structlog.get_logger(__name__)

REPORT_KEY = "call_review_report"
RUN_HOUR_UTC = 9  # ~4-5 AM US Eastern: after the day's calls, before the team starts

ISSUES: dict[str, tuple[str, str]] = {
    # key: (title, what to fix)
    "hung_up_on_lead": ("Hung up while the lead was talking",
                        "The lead said something real after the agent ended the call."),
    "ended_twice": ("Tried to end the call twice", "The first hang-up didn't take, or the agent kept talking."),
    "hearing_check_after_answer": ("Asked \"can you hear me?\" right after the lead spoke",
                                   "The silence check fired or the agent didn't hear a real answer."),
    "booking_claim_without_booking": ("Said it was booked, but nothing was booked",
                                      "The agent claimed a booking with no successful booking."),
    "booking_failed": ("Booking failed", "The calendar refused or errored on book_appointment."),
    "transfer_failed": ("Transfer didn't connect", "transfer_call failed or the teammate never picked up."),
    "tool_error": ("A tool errored", "A calendar, CRM or other tool returned an error during the call."),
    "repeated_line": ("Repeated the same line", "The agent said the same sentence twice (a loop)."),
    "email_asked_3x": ("Asked for the email 3+ times", "Email capture kept failing."),
    "spoke_internal_text": ("Read internal text out loud", "Notes, a summary, or a tool name was spoken."),
    "slow_replies": ("Slow replies", "The average gap before the agent answered was over 2.5 seconds."),
}

_GOODBYE = re.compile(r"^(?:ok(?:ay)?|alright|all right|yes|yeah|yep|sure|great|perfect|cool|got it|sounds good|"
                      r"thanks?(?: you)?(?: so much| very much)?|thank you|bye|goodbye|bye bye|you too|"
                      r"have a (?:good|great|nice) (?:one|day|night|evening)|talk (?:to you )?(?:soon|later|then)|"
                      r"see you|take care|cheers|appreciate it|[\s,.!?])+$", re.I)
_HEARING = re.compile(r"\b(?:can you hear me|are you still there|you still there|hello\?)", re.I)
_EMAIL_ASK = re.compile(r"\b(?:best|what(?:'s| is)(?: the| your)?|your)\s+(?:best\s+)?e-?mail\b|"
                        r"\bspell (?:that|it|the email)\b", re.I)
_INTERNAL = re.compile(r"(?:^|[.!?]\s)(?:Call )?(?:[Ss]ummary|Outcome|Disposition|Next action)\s*[:\-–—]\s|"
                       r"\b(?:end_call|check_availability|book_appointment|transfer_call|meeting_booked)\b")
_NO_CONVO = {"no_answer", "voicemail", "failed", "busy"}


def _norm(text) -> str:
    return " ".join(str(text or "").replace("’", "'").split())


def _turns(call) -> list[dict]:
    return [t for t in (call.transcript or []) if isinstance(t, dict)]


def _tool_ok(t: dict) -> bool:
    if t.get("success") is False:
        return False
    res = t.get("result")
    return not (isinstance(res, dict) and res.get("error"))


def review_call(call) -> list[dict]:
    """The issues one call shows: [{issue, quote}]. Pure, so it's easy to test."""
    turns = _turns(call)
    if not turns or (call.outcome in _NO_CONVO and not any(t.get("role") == "user" for t in turns)):
        return []
    found: list[dict] = []

    def add(issue: str, quote: str = "") -> None:
        if not any(f["issue"] == issue for f in found):
            found.append({"issue": issue, "quote": _norm(quote)[:220]})

    tools = [(i, t) for i, t in enumerate(turns) if t.get("role") == "tool"]
    ends = [i for i, t in tools if t.get("tool") == "end_call"]
    if len(ends) > 1:
        add("ended_twice")
    if ends:
        after = [_norm(t.get("text")) for t in turns[ends[0] + 1:] if t.get("role") == "user"]
        real = [a for a in after if a and len(a.split()) >= 3 and not _GOODBYE.match(a)]
        if real:
            add("hung_up_on_lead", real[0])
    else:
        spoken = [t for t in turns if t.get("role") in ("user", "assistant") and _norm(t.get("text"))]
        last = spoken[-1] if spoken else None
        if (last and last.get("role") == "user" and call.outcome not in _NO_CONVO and call.outcome != "transferred"
                and len(_norm(last.get("text")).split()) >= 5 and not _GOODBYE.match(_norm(last.get("text")))):
            add("hung_up_on_lead", last.get("text"))

    prev = None
    for t in turns:
        role, text = t.get("role"), _norm(t.get("text"))
        if role == "assistant" and prev is not None and _HEARING.search(text):
            p = _norm(prev.get("text"))
            if prev.get("role") == "user" and len(p.split()) >= 3:
                add("hearing_check_after_answer", f"Lead: {p} / Agent: {text}")
        if role in ("user", "assistant") and text:
            prev = t

    booked = any(t.get("tool") == "book_appointment" and _tool_ok(t) for _, t in tools) or bool(call.meeting_link)
    from app.agent.speech_guard import BOOKING_CLAIM

    if not booked:
        claim = next((_norm(t.get("text")) for t in turns if t.get("role") == "assistant"
                      and BOOKING_CLAIM.search(_norm(t.get("text")))), None)
        if claim and any(t.get("tool") in ("check_availability", "book_appointment") for _, t in tools):
            add("booking_claim_without_booking", claim)
    for _, t in tools:
        name = t.get("tool") or ""
        if _tool_ok(t) or name in ("end_call", "answer_detection"):
            continue
        res = t.get("result")
        detail = (res.get("error") if isinstance(res, dict) else res) or ""
        if name == "book_appointment":
            add("booking_failed", str(detail))
        elif name == "transfer_call":
            add("transfer_failed", str(detail))
        else:
            add("tool_error", f"{name}: {detail}")
    for _, t in tools:
        res = t.get("result")
        if t.get("tool") == "transfer_call" and isinstance(res, dict) and res.get("status") not in (
                None, "connected", "transferred", "bridged", "ok"):
            add("transfer_failed", str(res.get("status")))

    lines = [_norm(t.get("text")).lower().strip(" .!?") for t in turns if t.get("role") == "assistant"]
    seen = Counter(x for x in lines if len(x.split()) >= 7)
    rep = next((x for x, n in seen.items() if n >= 2), None)
    if rep:
        add("repeated_line", rep)
    asks = [x for x in lines if _EMAIL_ASK.search(x)]
    if len(asks) >= 3:
        add("email_asked_3x", asks[-1])
    spoken_internal = next((_norm(t.get("text")) for t in turns if t.get("role") == "assistant"
                            and _INTERNAL.search(_norm(t.get("text")))), None)
    if spoken_internal:
        add("spoke_internal_text", spoken_internal)
    gap = (call.metrics or {}).get("avg_turn_gap") if isinstance(call.metrics, dict) else None
    if isinstance(gap, (int, float)) and gap > 2.5:
        add("slow_replies", f"average {gap:.1f}s")
    return found


async def build_report(db, *, hours: int = 24, org_id=None, limit: int = 3000) -> dict:
    from app.config import settings
    from app.models.account import Organization
    from app.models.agent import Agent
    from app.models.call_log import CallLog

    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    q = (select(CallLog).where(CallLog.started_at >= start, CallLog.transcript.is_not(None))
         .order_by(CallLog.started_at.desc()).limit(limit))
    if org_id:
        q = q.where(CallLog.org_id == org_id)
    calls = (await db.execute(q)).scalars().all()
    org_ids = {c.org_id for c in calls if c.org_id}
    agent_ids = {c.agent_id for c in calls if c.agent_id}
    orgs = {o.id: o.name for o in (await db.execute(select(Organization).where(Organization.id.in_(org_ids)))
                                   ).scalars()} if org_ids else {}
    agents = {a.id: a.name for a in (await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars()
              } if agent_ids else {}
    base = (settings.app_url or "https://blacksync.si").rstrip("/")

    by_issue: dict[str, list] = defaultdict(list)
    by_agent: Counter = Counter()
    reviewed = flagged = 0
    for c in calls:
        issues = review_call(c)
        if any(t.get("role") == "user" for t in _turns(c)):
            reviewed += 1
        if not issues:
            continue
        flagged += 1
        agent = agents.get(c.agent_id, "Unknown agent")
        for f in issues:
            by_agent[(orgs.get(c.org_id, "?"), agent)] += 1
            by_issue[f["issue"]].append({
                "call_id": str(c.id), "account": orgs.get(c.org_id, "?"), "account_id": str(c.org_id or ""), "agent": agent,
                "outcome": c.outcome, "at": c.started_at.isoformat() if c.started_at else None,
                "quote": f["quote"], "url": f"{base}/calls/{c.id}"})
    dial = await _dial_health(db, start, org_id, orgs)
    issues = [{"issue": k, "title": ISSUES[k][0], "why": ISSUES[k][1], "count": len(v), "examples": v[:8]}
              for k, v in sorted(by_issue.items(), key=lambda kv: -len(kv[1]))]
    return {"generated_at": end.isoformat(), "window_hours": hours, "calls_with_a_conversation": reviewed,
            "calls_flagged": flagged,
            "flag_rate": round(flagged / reviewed, 3) if reviewed else 0.0,
            "issues": issues, "dial_health": dial,
            "worst_agents": [{"account": a, "agent": g, "issues": n} for (a, g), n in by_agent.most_common(10)]}


async def _dial_health(db, start, org_id, orgs: dict) -> dict:
    """Placed vs failed calls in the window, per campaign, with the most common failure reasons."""
    from sqlalchemy import func

    from app.models.account import Organization
    from app.models.call_log import CallLog
    from app.models.campaign import Campaign

    q = (select(CallLog.org_id, CallLog.campaign_id, CallLog.outcome, CallLog.summary, func.count())
         .where(CallLog.started_at >= start, (CallLog.call_type.is_(None)) | (CallLog.call_type != "web"))
         .group_by(CallLog.org_id, CallLog.campaign_id, CallLog.outcome, CallLog.summary))
    if org_id:
        q = q.where(CallLog.org_id == org_id)
    rows = (await db.execute(q)).all()
    total = failed = answered = 0
    reasons: Counter = Counter()
    per: dict = defaultdict(lambda: {"placed": 0, "failed": 0, "answered": 0})
    for o, camp, outcome, summary, n in rows:
        total += n
        key = (o, camp)
        per[key]["placed"] += n
        if outcome == "failed":
            failed += n
            per[key]["failed"] += n
            reasons[_norm(summary).replace("Call failed — ", "") or "unknown"] += n
        elif outcome not in ("no_answer", "voicemail", "busy", "screened", None):
            answered += n
            per[key]["answered"] += n
    dq = (select(CallLog.extracted_data).where(CallLog.started_at >= start, CallLog.outcome == "failed",
                                               CallLog.extracted_data.is_not(None)).limit(2000))
    if org_id:
        dq = dq.where(CallLog.org_id == org_id)
    carrier: Counter = Counter()
    for (data,) in (await db.execute(dq)).all():
        err = (data.get("_dial_error") or data.get("dial_error")) if isinstance(data, dict) else None
        if err:
            carrier[re.sub(r"\+?\d{7,}", "…", _norm(err))[:160]] += 1
    camp_ids = {c for _, c in per if c}
    names = {c.id: c.name for c in (await db.execute(select(Campaign).where(Campaign.id.in_(camp_ids)))).scalars()
             } if camp_ids else {}
    missing = {o for o, _ in per if o and o not in orgs}
    if missing:
        orgs = {**orgs, **{x.id: x.name for x in (await db.execute(
            select(Organization).where(Organization.id.in_(missing)))).scalars()}}
    campaigns = sorted(({"account": orgs.get(o, "?"), "campaign": names.get(c, "No campaign"), **v,
                         "failed_rate": round(v["failed"] / v["placed"], 3) if v["placed"] else 0.0}
                        for (o, c), v in per.items() if v["placed"] >= 5),
                       key=lambda x: (-x["failed_rate"], -x["placed"]))
    return {"placed": total, "failed": failed, "answered": answered,
            "failed_rate": round(failed / total, 3) if total else 0.0,
            "answer_rate": round(answered / total, 3) if total else 0.0,
            "top_failure_reasons": [{"reason": r, "count": n} for r, n in reasons.most_common(6)],
            "carrier_errors": [{"reason": r, "count": n} for r, n in carrier.most_common(6)],
            "campaigns": campaigns[:15]}


async def save_report(db, report: dict) -> None:
    from app.models.billing import PlatformSetting

    row = await db.get(PlatformSetting, REPORT_KEY)
    if row is None:
        db.add(PlatformSetting(key=REPORT_KEY, value=report))
    else:
        row.value = report
    await db.commit()


async def latest_report(db) -> dict | None:
    from app.models.billing import PlatformSetting

    row = await db.get(PlatformSetting, REPORT_KEY)
    return row.value if row is not None else None


def _seconds_until_next_run(now: datetime) -> float:
    nxt = now.replace(hour=RUN_HOUR_UTC, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def start_worker():
    from app.database import AsyncSessionLocal

    async def loop():
        while True:
            await asyncio.sleep(_seconds_until_next_run(datetime.now(timezone.utc)))
            try:
                async with AsyncSessionLocal() as db:
                    report = await build_report(db, hours=24)
                    await save_report(db, report)
                log.info("call_review_done", flagged=report["calls_flagged"],
                         reviewed=report["calls_with_a_conversation"])
            except Exception as exc:
                log.warning("call_review_failed", error=str(exc)[:200])
                await asyncio.sleep(60)

    return asyncio.create_task(loop())
