"""
Sparky's extra abilities: reading Excel uploads, the daily report (in chat and by email each morning) and
follow-up emails to contacts after calls. Every email to a contact is shown in full and approved by the user first
(see routers/sparky.py); the daily report only ever goes to the Sparky user themselves.
"""

from __future__ import annotations

import asyncio
import csv
import html
import io
import uuid
from datetime import date, datetime, timedelta, timezone
from email.utils import formataddr, parseaddr
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from sqlalchemy import select

from app.config import settings

log = structlog.get_logger(__name__)

MAX_ROWS = 50_000
FOLLOW_UP_DAILY_CAP = 100   # follow-up emails per account per day
FOLLOW_UP_BATCH = 20        # per approval
REPEAT_DAYS = 3             # don't email the same contact again within this many days


# ── Excel ─────────────────────────────────────────────────────────────────────

def xlsx_to_csv(data: bytes) -> str:
    """The first sheet with data, as CSV text (dates as YYYY-MM-DD, whole numbers without .0)."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError("That Excel file couldn't be read. Save it again as .xlsx or CSV and re-attach it.") from exc
    try:
        for ws in wb.worksheets:
            out, w, rows = io.StringIO(), None, 0
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else _cell(v) for v in row]
                while cells and cells[-1] == "":
                    cells.pop()
                if not any(cells):
                    continue
                if w is None:
                    w = csv.writer(out, lineterminator="\n")
                w.writerow(cells)
                rows += 1
                if rows > MAX_ROWS:
                    raise ValueError(f"That sheet has more than {MAX_ROWS:,} rows. Split it into smaller files.")
            if rows:
                return out.getvalue()
    finally:
        wb.close()
    raise ValueError("That Excel file has no rows.")


def _cell(v) -> str:
    if isinstance(v, datetime):
        return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.isoformat(sep=" ", timespec="minutes")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return str(v).strip()


# ── Daily report ──────────────────────────────────────────────────────────────

def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "America/New_York")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/New_York")


async def report_data(db, org_id: uuid.UUID, days: int = 1) -> dict:
    """What happened on the account's calls in the last `days` days (outbound review plus inbound and meetings)."""
    from sqlalchemy import func

    from app.models.call_log import CallLog
    from app.routers.sparky import call_review

    data = await call_review(db, org_id, days)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    data["inbound_calls"] = int((await db.execute(select(func.count()).select_from(CallLog).where(
        CallLog.org_id == org_id, CallLog.started_at >= since, CallLog.call_type == "inbound"))).scalar_one())
    data["meetings_booked"] = int((data.get("outcomes") or {}).get("meeting_booked", 0))
    return data


def report_html(org_name: str, first_name: str, data: dict) -> tuple[str, str]:
    """(subject, html) for the morning email."""
    from app.services import email_templates as t

    calls, booked = data.get("outbound_calls", 0), data.get("meetings_booked", 0)
    pick = data.get("pickup_rate_pct")
    subject = f"Sparky daily report: {calls} calls, {booked} meeting{'s' if booked != 1 else ''} booked"
    e = html.escape
    lines = [
        f"Outbound calls: <strong>{calls}</strong>" + (f" · pickup rate {pick}%" if pick is not None else ""),
        f"Answered by a person: <strong>{data.get('answered_by_a_person', 0)}</strong>",
        f"Meetings booked: <strong>{booked}</strong>",
        f"Inbound calls: <strong>{data.get('inbound_calls', 0)}</strong>",
    ]
    body = t.p("<br>".join(lines), muted=False)
    camps = data.get("by_campaign") or {}
    if camps:
        rows = "<br>".join(f"{e(name)}: {v['calls']} calls, {v['answered']} answered, {v['hot']} hot"
                           for name, v in sorted(camps.items(), key=lambda x: -x[1]["calls"])[:8])
        body += t.p("<strong>By campaign</strong><br>" + rows)
    hot = data.get("hot_leads") or []
    if hot:
        items = "<br><br>".join(
            f"<strong>{e(h.get('name') or 'Unknown')}</strong> {e(h.get('phone') or '')} · "
            f"{e((h.get('outcome') or '').replace('_', ' '))}<br>{e(h.get('summary') or '')}" for h in hot[:10])
        body += t.p("<strong>Hot leads</strong><br>" + items)
    elif not calls:
        body += t.p("No outbound calls in the last 24 hours.")
    url = (settings.app_url or "https://blacksync.si").rstrip("/")
    body += t.button(f"{url}/sparky", "Open Sparky")
    out = t.layout(title=subject, preheader=f"{org_name}: the last 24 hours of calls.",
                   heading=f"Good morning{', ' + e(first_name) if first_name else ''}", body_html=body,
                   footer_note="You get this because you turned on Sparky's daily report. Ask Sparky to stop it any time.")
    return subject, out


async def send_due_reports(now: datetime | None = None) -> int:
    """Send each daily report whose local hour has come and that hasn't gone out today."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization, User
    from app.models.sparky import SparkyReport
    from app.routers import sparky as sp
    from app.services import email

    now = now or datetime.now(timezone.utc)
    sent = 0
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(SparkyReport).where(SparkyReport.enabled.is_(True)))).scalars().all()
        for r in rows:
            local = now.astimezone(_tz(r.timezone))
            today = local.date().isoformat()
            if r.last_sent_on == today or local.hour < r.hour:
                continue
            user, org = await db.get(User, r.user_id), await db.get(Organization, r.org_id)
            if user is None or org is None or not user.email:
                continue
            if not await sp.has_access(db, org.id, user):
                continue  # Sparky isn't open to this person
            try:
                data = await report_data(db, org.id, 1)
                subject, body = report_html(org.name, user.first_name or "", data)
                ok = await email.send_email(user.email, subject, body, kind="sparky_report",
                                            idempotency_key=f"sparky-report:{r.id}:{today}")
            except Exception as exc:
                log.warning("sparky_report_failed", report=str(r.id), error=str(exc)[:200])
                continue
            r.last_sent_on = today  # once a day, even if email is off (no retry storm)
            await db.commit()
            sent += int(bool(ok))
    return sent


def start_worker():
    async def loop():
        while True:
            try:
                await send_due_reports()
            except Exception as exc:
                log.warning("sparky_report_worker_failed", error=type(exc).__name__)
            await asyncio.sleep(300)
    return asyncio.create_task(loop())


# ── Follow-up emails ──────────────────────────────────────────────────────────

def sender_for(user, org) -> str:
    """"Pat Lee at Acme" from BlackSync's own address; replies go to the user (reply_to)."""
    _, addr = parseaddr(settings.email_from)
    who = (user.full_name or "").strip()
    label = f"{who} at {org.name}" if who else org.name
    return formataddr((label[:120], addr or "notifications@blacksync.ai"))


def follow_up_html(body: str, user, org) -> str:
    paras = [p.strip() for p in (body or "").replace("\r", "").split("\n\n") if p.strip()]
    inner = "".join(f'<p style="margin:0 0 14px 0;">{html.escape(p).replace(chr(10), "<br>")}</p>' for p in paras)
    note = html.escape(f"Sent by {user.full_name or user.email} at {org.name}. Reply to this email to reach them.")
    return (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#18181b;">{inner}'
            f'<p style="margin:24px 0 0 0;font-size:12px;color:#71717a;">{note}</p></div>')


async def account_snapshot(db, ctx) -> str:
    """A compact picture of the account for Sparky's system prompt, so it knows the agents, campaigns, numbers and
    balance without spending steps looking them up (ids included, so it never has to ask for one)."""
    from sqlalchemy import func, select

    from app.models.agent import Agent
    from app.models.billing import PhoneNumber
    from app.models.campaign import Campaign
    from app.models.crm import CrmConnection
    from app.models.lead import Lead

    org = ctx.org
    agents = (await db.execute(select(Agent.id, Agent.name, Agent.status, Agent.enable_booking,
                                      Agent.calendar_provider).where(Agent.org_id == org.id)
                               .order_by(Agent.created_at.desc()).limit(15))).all()
    camps = (await db.execute(select(Campaign.id, Campaign.name, Campaign.status, Campaign.direction)
                              .where(Campaign.org_id == org.id, Campaign.status != "archived")
                              .order_by(Campaign.created_at.desc()).limit(15))).all()
    nums = (await db.execute(select(PhoneNumber.id, PhoneNumber.number, PhoneNumber.inbound_agent_id)
                             .where(PhoneNumber.org_id == org.id, PhoneNumber.status == "active").limit(30))).all()
    contacts = (await db.execute(select(func.count()).select_from(Lead).where(Lead.org_id == org.id))).scalar() or 0
    crms = (await db.execute(select(CrmConnection.provider, CrmConnection.status)
                             .where(CrmConnection.org_id == org.id))).all()
    agent_names = {a.id: a.name for a in agents}
    credits = "unlimited" if org.unlimited_credits else f"{float(org.credits_balance or 0):,.0f}"
    lines = [f"Calling credits: {credits}. Contacts: {contacts:,}. Time zone: {org.timezone or 'America/New_York'}.",
             f"Your role here: {ctx.role}. " + ("Can buy numbers and spend from the wallet." if ctx.can_manage else
                                                 "A member: can't buy numbers or spend from the wallet; say an owner "
                                                 "or admin can.")]
    lines.append("Agents: " + ("; ".join(f"{a.name} [{a.status}] id={a.id}" for a in agents) or "none yet"))
    lines.append("Campaigns: " + ("; ".join(f"{c.name} [{c.status}{', inbound' if c.direction == 'inbound' else ''}]"
                                            f" id={c.id}" for c in camps) or "none yet"))
    lines.append("Phone numbers: " + ("; ".join(
        f"{n.number} id={n.id}" + (f" answers with {agent_names.get(n.inbound_agent_id, 'an agent')}"
                                   if n.inbound_agent_id else "") for n in nums) or "none yet"))
    lines.append("CRMs: " + (", ".join(f"{c.provider}{'' if c.status == 'connected' else ' (error)'}" for c in crms)
                             or "none connected"))
    from app.models.apps import AppConnection

    connected = (await db.execute(select(AppConnection.app).where(AppConnection.org_id == org.id))).scalars().all()
    lines.append("Apps (calendar/email/Zoom): " + (", ".join(connected) or "none connected"))
    booking = [f"{a.name}: {a.calendar_provider or 'calcom'}" for a in agents if a.enable_booking]
    lines.append("Agents that book meetings: " + ("; ".join(booking) or "none"))
    return "\n".join(lines)
