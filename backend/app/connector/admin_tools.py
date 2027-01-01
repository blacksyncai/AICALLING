"""
Tools for the BlackSync Admin MCP server (app/routers/admin_mcp.py), a separate connector for platform admins.

It serves these admin tools plus every regular connector tool with an optional account_id, so the admin can do
anything a customer's own connector can do, in any account. admin_use_account sets the default account.
Every call is written to admin_mcp_actions.
"""

from __future__ import annotations

import uuid

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select

from app.connector.tools import LIMIT, STR, Session, Tool, ToolError, _int, _uuid
from app.models.account import Organization
from app.services.auth import Context


@dataclass
class AdminSession(Session):
    """A regular tool session, aimed at whichever customer account the admin picked."""

    token: Any = None  # the BlackSync Admin connection (OAuthToken)

    def need_account(self) -> Context:
        if self.ctx is None:
            raise ToolError("Pick the customer account first: find it with admin_list_accounts, then call "
                            "admin_use_account, or pass account_id to this tool.")
        return self.ctx

ADMIN_TOOLS: dict[str, Tool] = {}

ACCOUNT_ID = {"type": "string", "description": "The customer account's id (from admin_list_accounts)."}


def admin_tool(name: str, title: str, description: str, properties: dict | None = None,
               required: list[str] | None = None, **flags):
    def wrap(fn):
        schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
        if required:
            schema["required"] = required
        ADMIN_TOOLS[name] = Tool(name, title, ("Platform admin only. " + description.strip()), schema, fn, **flags)
        return fn
    return wrap


async def _org(s: Session, args: dict, key: str = "account_id") -> Organization:
    org_id = _uuid(args, key)
    org = await s.db.get(Organization, org_id)
    if org is None:
        raise ToolError("No account with that id. Use admin_list_accounts to find it.")
    return org


@admin_tool("admin_list_accounts", "All customer accounts",
            """Every account on BlackSync with its owner, plan, credits, agents, contacts and recent usage.
Search by account name or owner email.""",
            {"query": STR, "limit": LIMIT})
async def admin_list_accounts(s: Session, args: dict) -> dict:
    from app.routers.admin import list_orgs

    rows = (await list_orgs(s.user, s.db, str(args.get("query") or "")))["orgs"]
    limit = _int(args, "limit", 25, 1, 100)
    keep = ("id", "name", "status", "plan", "credits_balance", "unlimited_credits", "industry", "owner", "members",
            "agents", "contacts", "phone_numbers", "usage_30d", "last_call_at", "created_at")
    return {"total": len(rows), "accounts": [{k: r.get(k) for k in keep} for r in rows[:limit]],
            "current_account_id": str(s.token.admin_org_id) if s.token and s.token.admin_org_id else None}


@admin_tool("admin_get_account", "Open a customer account",
            "One account in full: team, usage, agent/campaign/contact counts and the latest credit transactions.",
            {"account_id": ACCOUNT_ID}, ["account_id"])
async def admin_get_account(s: Session, args: dict) -> dict:
    from app.routers.admin import get_org

    org = await _org(s, args)
    data = await get_org(org.id, s.user, s.db)
    data["transactions"] = data.get("transactions", [])[:10]
    return data


@admin_tool("admin_use_account", "Work inside a customer account",
            """Sets the account every other BlackSync tool acts in from now on (agents, contacts, campaigns,
knowledge, calls, CRM, Radar...). Always tell the user which account you switched to before changing anything.""",
            {"account_id": ACCOUNT_ID}, ["account_id"], read_only=False, idempotent=True)
async def admin_use_account(s: Session, args: dict) -> dict:
    org = await _org(s, args)
    s.token.admin_org_id = org.id
    await s.db.commit()
    return {"account": {"id": str(org.id), "name": org.name},
            "note": f"Now working in {org.name}. Every tool acts in this account until you switch again."}


@admin_tool("admin_add_credits", "Add or remove calling credits",
            """Adds calling credits to an account (a negative amount removes them; never below zero). Audited.
Without confirmed=true it only shows what would change: tell the user and repeat with confirmed=true once they agree.""",
            {"account_id": ACCOUNT_ID, "amount": {"type": "integer", "minimum": -1_000_000, "maximum": 1_000_000},
             "note": {"type": "string", "description": "Why (shown in the account's credit history)."},
             "confirmed": {"type": "boolean"}},
            ["account_id", "amount"], read_only=False, destructive=True)
async def admin_add_credits(s: Session, args: dict) -> dict:
    from app.routers.admin import CreditGrant, grant_credits

    org = await _org(s, args)
    try:
        amount = int(args.get("amount"))
    except (TypeError, ValueError):
        raise ToolError("amount must be a whole number of credits.")
    if amount == 0:
        raise ToolError("Enter a non-zero amount.")
    await s.db.refresh(org, ["credits_balance"])
    before = org.credits_balance or 0
    if not args.get("confirmed"):
        return {"needs_confirmation": True, "account": org.name, "balance_now": before,
                "balance_after": max(0, before + amount),
                "note": "Confirm with the user, then repeat with confirmed=true."}
    try:
        out = await grant_credits(org.id, CreditGrant(amount=amount, note=str(args.get("note") or "")[:300]),
                                  s.user, s.db)
    except HTTPException as exc:
        raise ToolError(str(exc.detail))
    return {"account": org.name, "balance": out["balance"]}


@admin_tool("admin_create_api_key", "Create an API key for an account",
            """Creates a BlackSync API key (bsk_…) for an account, e.g. for its own software or n8n to use the public
API (/api/v1, including /api/v1/skip-trace). The full key is shown only in this reply. Audited.""",
            {"account_id": ACCOUNT_ID, "name": {"type": "string", "description": "What it's for, e.g. 'MLS app (n8n)'."}},
            ["account_id"], read_only=False)
async def admin_create_api_key(s: Session, args: dict) -> dict:
    from app.models.account import ApiKey
    from app.services.auth import generate_api_key, sha256

    org = await _org(s, args)
    raw = generate_api_key()
    key = ApiKey(id=uuid.uuid4(), org_id=org.id, name=str(args.get("name") or "API key").strip()[:100] or "API key",
                 prefix=raw[:10], key_hash=sha256(raw), created_by=s.user.id)
    s.db.add(key)
    await s.db.commit()
    return {"account": org.name, "name": key.name, "key": raw,
            "note": "Shown only once. Use it as: Authorization: Bearer <key>."}


@admin_tool("admin_find_phone_number", "Find which account has a phone number",
            "Looks a phone number up across every account: which account it's on, its carrier and whether it's the "
            "default there. Use this before moving a number.",
            {"number": {"type": "string", "description": "The phone number, e.g. +14155550123."}}, ["number"])
async def admin_find_phone_number(s: Session, args: dict) -> dict:
    from app.models.billing import PhoneNumber
    from app.services.contacts import normalize_phone

    number = normalize_phone(str(args.get("number") or ""))
    rows = (await s.db.execute(select(PhoneNumber).where(PhoneNumber.number == number))).scalars().all()
    if not rows:
        raise ToolError(f"{number or 'That number'} isn't on BlackSync.")
    out = []
    for r in rows:
        org = await s.db.get(Organization, r.org_id) if r.org_id else None
        out.append({"number_id": str(r.id), "number": r.number, "status": r.status, "carrier": r.carrier or "twilio",
                    "is_default": bool(r.is_default), "account_id": str(org.id) if org else None,
                    "account": org.name if org else None})
    return {"numbers": out}


@admin_tool("admin_move_phone_number", "Move a phone number to another account",
            """Moves a phone number that's on the wrong account to the right one. The number keeps working (nothing
changes at the carrier). In the old account it's removed from campaigns, rotations, agent caller IDs and inbound
routing; in the new account it's added to the numbers list (and becomes the default if it's that account's first).
Without confirmed=true it only shows what would change: tell the user and repeat with confirmed=true once they agree.""",
            {"number": {"type": "string", "description": "The phone number to move, e.g. +14155550123."},
             "to_account_id": {**ACCOUNT_ID, "description": "The account that should have the number."},
             "confirmed": {"type": "boolean"}},
            ["number", "to_account_id"], read_only=False, destructive=True)
async def admin_move_phone_number(s: Session, args: dict) -> dict:
    from app.models.billing import BillingAudit, PhoneNumber
    from app.services import telephony
    from app.services.contacts import normalize_phone

    number = normalize_phone(str(args.get("number") or ""))
    row = (await s.db.execute(select(PhoneNumber).where(PhoneNumber.number == number,
                                                        PhoneNumber.status == "active"))).scalar_one_or_none()
    if row is None:
        raise ToolError(f"{number or 'That number'} isn't an active number on any account.")
    target = await _org(s, args, "to_account_id")
    source = await s.db.get(Organization, row.org_id) if row.org_id else None
    if source is not None and source.id == target.id:
        raise ToolError(f"{number} is already on {target.name}.")
    if not args.get("confirmed"):
        return {"needs_confirmation": True, "number": number, "from_account": source.name if source else None,
                "to_account": target.name, "was_default_on_old_account": bool(row.is_default),
                "note": "Confirm with the user, then repeat with confirmed=true."}
    try:
        await telephony.move_number(s.db, row, target.id)
    except telephony.TelephonyError as exc:
        raise ToolError(str(exc))
    s.db.add(BillingAudit(admin_id=s.user.id, org_id=target.id, target="phone_number",
                          previous=(source.name if source else "none")[:64], adjustment="moved", new=target.name[:64],
                          reason=f"{number} moved from {source.name if source else 'no account'} to {target.name}"))
    await s.db.commit()
    from app.routers.phone_numbers import _sync_billing

    for org_id in filter(None, {source.id if source else None, target.id}):
        await _sync_billing(s.db, org_id)  # extra-number charges follow the number
    return {"number": number, "from_account": source.name if source else None, "to_account": target.name,
            "is_default_on_new_account": bool(row.is_default)}


@admin_tool("admin_activity", "Admin action log",
            "The latest tool calls made in admin mode (any connection), newest first. Optionally one account only.",
            {"account_id": {**ACCOUNT_ID, "description": "Only this account (optional)."}, "limit": LIMIT})
async def admin_activity(s: Session, args: dict) -> dict:
    from app.models.oauth import AdminMcpAction

    q = select(AdminMcpAction).order_by(AdminMcpAction.created_at.desc()).limit(_int(args, "limit", 30, 1, 100))
    org_id = _uuid(args, "account_id", False)
    if org_id:
        q = q.where(AdminMcpAction.org_id == org_id)
    rows = (await s.db.execute(q)).scalars().all()
    return {"actions": [{"at": r.created_at.isoformat() if r.created_at else None, "account": r.org_name or None,
                         "tool": r.tool, "changed_something": not r.read_only, "ok": r.ok,
                         "error": r.error or None} for r in rows]}


def with_account_id(t: Tool) -> dict:
    """A regular tool's descriptor with the optional account_id an admin can pass to aim it at one account."""
    d = t.descriptor()
    schema = {**d["inputSchema"], "properties": {
        **d["inputSchema"].get("properties", {}),
        "account_id": {"type": "string", "description": "Admin mode: the customer account to act in (defaults to "
                                                          "the one picked with admin_use_account)."}}}
    return {**d, "inputSchema": schema}


def parse_account_id(raw) -> uuid.UUID | None:
    if raw in (None, ""):
        return None
    try:
        return uuid.UUID(str(raw).split(":")[-1])
    except ValueError:
        raise ToolError(f"account_id isn't a valid id: {raw}")


async def _set_call_result(db, call, outcome: str | None, summary: str | None, meeting_time: str | None) -> None:
    """A result set by hand: it sticks through re-analysis, and the contact's status follows it."""
    from app.models.lead import Lead
    from app.services.contacts import next_status

    ra = dict(call.response_analysis or {})
    if outcome:
        call.outcome = outcome
        call.status = {"no_answer": "no_answer", "voicemail": "no_answer", "failed": "failed"}.get(outcome, "completed")
        ra["_manual_outcome"] = outcome
        ra["response"] = outcome
        # A reason the analysis gave for the old result ("bad timing") no longer fits a hand-set one.
        ra.pop("reason", None)
        ra.pop("reason_quote", None)
        if outcome == "meeting_booked":
            ra["next_action"], ra["meeting_response"] = "meeting_booked", "accepted"
        if call.lead_id:
            lead = await db.get(Lead, call.lead_id)
            if lead is not None and lead.org_id == call.org_id:
                lead.status = next_status(None, outcome) or lead.status
    if meeting_time:
        call.agreed_meeting_time = meeting_time
        ra["timeline"] = meeting_time
    call.response_analysis = ra
    if summary:
        call.summary = summary
        data = dict(call.extracted_data or {})
        data["_manual_summary"] = summary
        call.extracted_data = data
    await db.commit()


@admin_tool("admin_call_review", "Call review: what went wrong on recent calls",
            """Failure patterns across every account's recent calls, read from transcripts: hung up while the lead
was talking, "can you hear me?" right after they answered, said booked but nothing was booked, failed transfers and
bookings, tool errors, loops, slow replies. Each issue lists example calls with the line that shows it. Without
hours it returns last night's saved report; with hours it scans that window now. Read-only.""",
            {"hours": {"type": "integer", "description": "Scan the last N hours now (1-336). Omit for last night's "
                                                         "report."},
             "account_id": {**ACCOUNT_ID, "description": "Only this account (optional)."}})
async def admin_call_review(s: Session, args: dict) -> dict:
    from app.services import call_review as cr

    hours = _int(args, "hours", 0, 0, 336)
    org_id = _uuid(args, "account_id", False)
    if not hours and not org_id:
        saved = await cr.latest_report(s.db)
        if saved:
            return saved
    return await cr.build_report(s.db, hours=hours or 24, org_id=org_id)


@admin_tool("admin_correct_call", "Correct a call's transcript or recording",
            """Fix a call whose transcript was lost or garbled (for example a call cut off by a restart): replace
its transcript with what was actually said, optionally trim the recording to the first keep_seconds (the untouched
original is kept next to it), then re-run the AI analysis so the summary, result and extracted details update.
Or set the result by hand: outcome (sticks through later re-analysis), summary, meeting_time and next step.
The original transcript is saved on the call. Without confirmed=true it only shows what would change.""",
            {"account_id": ACCOUNT_ID, "call_id": {"type": "string"},
             "transcript": {"type": "array", "items": {"type": "object", "properties": {
                 "role": {"type": "string", "enum": ["assistant", "user"]}, "text": {"type": "string"}},
                 "required": ["role", "text"]}, "description": "assistant = the agent, user = the contact."},
             "keep_seconds": {"type": "number", "description": "Trim the recording to this many seconds (optional)."},
             "outcome": {"type": "string", "description": "Set the call's result by hand, e.g. meeting_booked, callback."},
             "summary": {"type": "string", "description": "Replace the call summary."},
             "meeting_time": {"type": "string", "description": "The agreed meeting or call time, e.g. "
                                                                 "\"Tuesday, November 17 at 12:00 PM\"."},
             "confirmed": {"type": "boolean"}},
            ["account_id", "call_id"], read_only=False, destructive=True)
async def admin_correct_call(s: Session, args: dict) -> dict:
    from datetime import datetime, timezone

    from app.models.call_log import CallLog
    from app.services import recordings

    org = await _org(s, args)
    call = await s.db.get(CallLog, _uuid(args, "call_id"))
    if call is None or call.org_id != org.id:
        raise ToolError("No call with that id in this account.")
    turns = [{"role": t["role"], "text": " ".join(str(t.get("text") or "").split())[:2000]}
             for t in (args.get("transcript") or []) if isinstance(t, dict) and t.get("role") in ("assistant", "user")]
    turns = [t for t in turns if t["text"]]
    keep = args.get("keep_seconds")
    if keep is not None:
        try:
            keep = float(keep)
        except (TypeError, ValueError):
            raise ToolError("keep_seconds must be a number.")
        if not call.recording_key:
            raise ToolError("This call has no stored recording to trim.")
    from app.models.call_log import CALL_OUTCOMES

    outcome = (args.get("outcome") or "").strip() or None
    summary = " ".join(str(args.get("summary") or "").split()) or None
    meeting_time = " ".join(str(args.get("meeting_time") or "").split()) or None
    if outcome and outcome not in CALL_OUTCOMES:
        raise ToolError(f"Unknown outcome {outcome!r}. One of: {', '.join(CALL_OUTCOMES)}.")
    if not turns and keep is None and not (outcome or summary or meeting_time):
        raise ToolError("Give a transcript, keep_seconds, an outcome, a summary or a meeting_time.")
    if not args.get("confirmed"):
        return {"needs_confirmation": True, "account": org.name, "call_id": str(call.id),
                "transcript_turns_now": len(call.transcript or []), "transcript_turns_after": len(turns) or None,
                "trim_recording_to_seconds": keep, "outcome_now": call.outcome, "outcome_after": outcome,
                "summary_after": summary, "meeting_time_after": meeting_time,
                "note": "Confirm with the user, then repeat with confirmed=true."}
    if turns or keep is not None:
        from app.services.call_corrections import apply_correction

        await apply_correction(s.db, call, turns, keep, by=getattr(s.user, "email", None))
    if outcome or summary or meeting_time:
        await _set_call_result(s.db, call, outcome, summary, meeting_time)
    return {"account": org.name, "call_id": str(call.id), "outcome": call.outcome, "summary": call.summary,
            "extracted": {k: v for k, v in (call.extracted_data or {}).items() if not k.startswith("_")},
            "recording_trimmed_to": keep}


@admin_tool("admin_resync_call_crm", "Send one call to a CRM again",
            """Re-run one finished call through a connected CRM's sync with that integration's current settings
(outcome-to-stage mapping, note contents, contact creation): logs the call again and moves the contact/deal to the
stage the current mapping gives. Only that call and that CRM; places no calls. Without confirmed=true it only shows
what would be sent.""",
            {"account_id": ACCOUNT_ID, "call_id": {"type": "string"},
             "crm": {"type": "string", "description": "The CRM's key from list_crm_integrations, e.g. blacksync_crm."},
             "confirmed": {"type": "boolean"}},
            ["account_id", "call_id", "crm"], read_only=False, destructive=True)
async def admin_resync_call_crm(s: Session, args: dict) -> dict:
    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.models.crm import CrmConnection, CrmSyncLog
    from app.models.lead import Lead
    from app.services.crm import sync
    from app.services.crm.blacksync_delivery import completed_call_data
    from app.services.crm.http import CrmError

    org = await _org(s, args)
    call = await s.db.get(CallLog, _uuid(args, "call_id"))
    if call is None or call.org_id != org.id:
        raise ToolError("No call with that id in this account.")
    if call.call_type not in ("outbound", "inbound"):
        raise ToolError("Only phone calls sync to a CRM.")
    key = str(args.get("crm") or "").strip()
    conn = (await s.db.execute(select(CrmConnection).where(
        CrmConnection.org_id == org.id, CrmConnection.provider == key))).scalar_one_or_none()
    if conn is None:
        raise ToolError(f"No {key!r} CRM connected to this account.")
    lead = await s.db.get(Lead, call.lead_id) if call.lead_id else None
    agent = await s.db.get(Agent, call.agent_id) if call.agent_id else None
    if not args.get("confirmed"):
        return {"needs_confirmation": True, "account": org.name, "crm": key, "call_id": str(call.id),
                "contact": lead.name if lead else call.to_phone, "outcome": call.outcome,
                "settings": sync.conn_settings(conn),
                "note": "Logs this call in the CRM again (it may show a second call activity) and applies the "
                        "current stage mapping. Confirm with the user, then repeat with confirmed=true."}
    before = select(func.max(CrmSyncLog.created_at)).where(CrmSyncLog.connection_id == conn.id)
    since = (await s.db.execute(before)).scalar()
    error = None
    try:
        await sync.push_call_to(s.db, conn, completed_call_data(call, lead, agent), raise_errors=True)
    except (CrmError, KeyError, ValueError, TypeError) as exc:
        error = str(exc)
    await s.db.commit()
    q = select(CrmSyncLog).where(CrmSyncLog.connection_id == conn.id, CrmSyncLog.call_id == call.id)
    if since is not None:
        q = q.where(CrmSyncLog.created_at > since)
    logs = (await s.db.execute(q.order_by(CrmSyncLog.created_at))).scalars().all()
    return {"account": org.name, "crm": key, "call_id": str(call.id), "error": error,
            "result": [{"status": l.status, "message": l.message} for l in logs]
                      or ["Nothing sent: this integration's settings skip this call (e.g. call logging off or "
                          "this outcome filtered out)."]}


@admin_tool("admin_check_calendar", "Check an agent's calendar booking setup",
            "Read-only check of an agent's Cal.com connection: whether its key and event type work, what the event "
            "type requires to book (booking questions, attendee phone, location), and the calendar's own error "
            "messages from the agent's recent booking attempts. Never creates a booking.",
            {"agent_id": {"type": "string", "description": "The agent's id."}}, ["agent_id"])
async def admin_check_calendar(s: Session, args: dict) -> dict:
    import uuid as _uuid

    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.services import calendar
    from app.services.secret_store import decrypt_value

    try:
        agent = await s.db.get(Agent, _uuid.UUID(str(args.get("agent_id") or "")))
    except ValueError:
        agent = None
    if agent is None:
        raise ToolError("No agent with that id.")
    provider = agent.calendar_provider or "calcom"
    out: dict = {"agent": agent.name, "account_id": str(agent.org_id), "booking_enabled": bool(agent.enable_booking),
                 "provider": provider, "event_type_id": agent.calcom_event_type_id or None,
                 "key_saved": bool(agent.calcom_api_key_enc), "calendar_timezone": agent.calendar_timezone or None}
    if provider == "calcom":
        out["event_type"] = await calendar.event_type_check(decrypt_value(agent.calcom_api_key_enc),
                                                            agent.calcom_event_type_id)
    rows = (await s.db.execute(select(CallLog.id, CallLog.started_at, CallLog.outcome, CallLog.transcript)
                               .where(CallLog.agent_id == agent.id).order_by(CallLog.started_at.desc()).limit(40))).all()
    attempts = []
    for cid, started, outcome, transcript in rows:
        for t in transcript or []:
            if t.get("role") == "tool" and t.get("tool") == "book_appointment":
                result = t.get("result") or {}
                attempts.append({"call_id": str(cid), "at": started.isoformat() if started else None,
                                 "call_outcome": outcome, "success": result.get("success") is not False,
                                 "result": result.get("output")})
    out["recent_booking_attempts"] = attempts[:15]
    return out


@admin_tool("admin_send_email", "Send an email from a BlackSync address",
            """Send one email from an @blacksync.ai address (e.g. a reminder to a customer). Without confirmed=true it
only shows the email that would go out: show it to the user and send only once they approve it.""",
            {"to": {"type": "string", "description": "The recipient's email address."},
             "subject": {"type": "string"},
             "html": {"type": "string", "description": "The email body as HTML."},
             "from_name": {"type": "string", "description": "Sender name, e.g. \"BlackSync Reminders\"."},
             "from_address": {"type": "string", "description": "Sender mailbox on blacksync.ai, e.g. reminders@blacksync.ai."},
             "confirmed": {"type": "boolean"}},
            ["to", "subject", "html"], read_only=False)
async def admin_send_email(s: Session, args: dict) -> dict:
    import re as _re

    from app.services.email import email_enabled, send_email

    to = str(args.get("to") or "").strip()
    subject = " ".join(str(args.get("subject") or "").split())[:200]
    html = str(args.get("html") or "")
    address = str(args.get("from_address") or "notifications@blacksync.ai").strip().lower()
    name = " ".join(str(args.get("from_name") or "BlackSync").split())[:60].replace("<", "").replace(">", "")
    if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", to, _re.I):
        raise ToolError("That isn't a valid recipient address.")
    if not _re.fullmatch(r"[a-z0-9._-]+@blacksync\.ai", address):
        raise ToolError("Send only from a blacksync.ai address (the domain verified for sending).")
    if not subject or not html.strip():
        raise ToolError("Give a subject and a body.")
    sender = f"{name} <{address}>"
    if not args.get("confirmed"):
        return {"needs_confirmation": True, "from": sender, "to": to, "subject": subject, "html": html,
                "note": "Show the user this email, then repeat with confirmed=true once they approve."}
    if not email_enabled():
        raise ToolError("Email sending isn't set up on the server (no Resend key).")
    ok = await send_email(to, subject, html, sender=sender, kind="admin")
    if not ok:
        raise ToolError("The email provider didn't accept it. Nothing was sent.")
    import structlog

    structlog.get_logger(__name__).info("admin_email_sent", to_domain=to.split("@")[-1],
                                        by=getattr(s.user, "email", None))
    return {"sent": True, "from": sender, "to": to, "subject": subject}


_OLD_ACCOUNT_REFS = ("speed_to_lead_agent_id", "speed_to_lead_since", "activity_agent_id", "auto_imports")


@admin_tool("admin_move_connections", "Move CRM connections and API keys to another account",
            """For a customer who moved to a new BlackSync account. CRM connections are copied to the new account with
the same saved key (nothing to re-enter); the old account keeps its copy until you disconnect it there. Settings
that point at the old account's agents or campaigns (speed-to-lead agent, activity agent, auto-imports) are left
off the copy. BlackSync API keys (bsk_…, e.g. the skip-trace API) are moved: the same key keeps working and now
acts in the new account. Without confirmed=true it only shows what would change.""",
            {"from_account_id": {**ACCOUNT_ID, "description": "The old account."},
             "to_account_id": {**ACCOUNT_ID, "description": "The new account."},
             "crms": {"type": "array", "items": {"type": "string"},
                      "description": "Providers to copy, e.g. [\"followupboss\"] (default: all)."},
             "api_keys": {"type": "boolean", "description": "Move the old account's active API keys (default true)."},
             "confirmed": {"type": "boolean"}},
            ["from_account_id", "to_account_id"], read_only=False, destructive=True)
async def admin_move_connections(s: Session, args: dict) -> dict:
    from datetime import datetime, timezone

    from app.models.account import ApiKey
    from app.models.billing import BillingAudit
    from app.models.crm import CrmConnection

    source, target = await _org(s, args, "from_account_id"), await _org(s, args, "to_account_id")
    if source.id == target.id:
        raise ToolError("Those are the same account.")
    wanted = {str(p).strip().lower() for p in (args.get("crms") or []) if str(p).strip()}
    conns = [c for c in (await s.db.execute(select(CrmConnection).where(CrmConnection.org_id == source.id))).scalars()
             if not wanted or c.provider in wanted]
    have = {c.provider for c in (await s.db.execute(
        select(CrmConnection).where(CrmConnection.org_id == target.id))).scalars()}
    keys = [] if args.get("api_keys") is False else list((await s.db.execute(
        select(ApiKey).where(ApiKey.org_id == source.id, ApiKey.revoked_at.is_(None)))).scalars())
    plan = {"from_account": source.name, "to_account": target.name,
            "crms_to_copy": [{"crm": c.provider, "connected_as": c.account_label,
                              "dropped_settings": sorted(k for k in (c.settings or {}) if k in _OLD_ACCOUNT_REFS)}
                             for c in conns if c.provider not in have],
            "crms_already_on_new_account": sorted(c.provider for c in conns if c.provider in have),
            "api_keys_to_move": [{"name": k.name, "prefix": k.prefix} for k in keys]}
    if not plan["crms_to_copy"] and not keys:
        raise ToolError(f"Nothing to move: {source.name} has no CRM connections or active API keys "
                        f"that {target.name} doesn't already have.")
    if not args.get("confirmed"):
        return {"needs_confirmation": True, **plan, "note": "Confirm with the user, then repeat with confirmed=true."}
    for c in conns:
        if c.provider in have:
            continue
        s.db.add(CrmConnection(
            id=uuid.uuid4(), org_id=target.id, provider=c.provider, method=c.method, secret_enc=c.secret_enc,
            config=dict(c.config or {}), account_label=c.account_label, status="connected",
            settings={k: v for k, v in (c.settings or {}).items() if k not in _OLD_ACCOUNT_REFS},
            created_at=datetime.now(timezone.utc)))
    for k in keys:
        k.org_id = target.id
    s.db.add(BillingAudit(admin_id=s.user.id, org_id=target.id, target="connections", previous=source.name[:64],
                          adjustment="moved", new=target.name[:64],
                          reason=(f"CRMs copied: {', '.join(x['crm'] for x in plan['crms_to_copy']) or 'none'}; "
                                  f"API keys moved: {len(keys)}")[:500]))
    await s.db.commit()
    return {**plan, "done": True,
            "next_step": "The old account still has its CRM copy: disconnect it there if it should stop syncing."}


@admin_tool("admin_set_prospector_key", "Turn on Prospector (Treg data key)",
            """Saves the Treg data key that powers Prospector (B2B lead finder) for every account, the same as
Admin → Billing → Prospector. The key is checked with Treg first, stored encrypted and never shown again. Audited.""",
            {"api_key": {"type": "string", "description": "The Treg API key."}}, ["api_key"], read_only=False)
async def admin_set_prospector_key(s: Session, args: dict) -> dict:
    from fastapi import HTTPException

    from app.routers.billing import TregKeyIn, connect_treg

    key = str(args.get("api_key") or "").strip()
    if len(key) < 10:
        raise ToolError("That doesn't look like a Treg key.")
    try:
        out = await connect_treg(TregKeyIn(api_key=key), s.user, s.db)
    except HTTPException as e:
        raise ToolError(str(e.detail))
    return {"connected": out["connected"], "key_hint": out["key_hint"], "treg_balance_usd": out.get("balance_usd"),
            "note": "Prospector is on for every account."}


@admin_tool("admin_sparky_access", "Who gets Sparky",
            """Shows or changes who can use Sparky, the in-app assistant. mode: "admins" (BlackSync staff only),
"beta" (staff + chosen accounts) or "all" (every account). add_account_id / remove_account_id manage the beta list.
With no arguments it only shows the current setting. Changes are audited.""",
            {"mode": {"type": "string", "enum": ["admins", "beta", "all"]},
             "add_account_id": STR, "remove_account_id": STR}, read_only=False)
async def admin_sparky_access(s: Session, args: dict) -> dict:
    from app.services.billing import settings_store

    mode = await settings_store.get(s.db, "sparky_access")
    beta = [str(x) for x in (await settings_store.get(s.db, "sparky_beta_orgs") or [])]
    changed = False
    for key, add in (("add_account_id", True), ("remove_account_id", False)):
        if args.get(key):
            org = await _org(s, args, key)
            if add and str(org.id) not in beta:
                beta.append(str(org.id))
            elif not add and str(org.id) in beta:
                beta.remove(str(org.id))
            changed = True
    if changed:
        await settings_store.set_value(s.db, "sparky_beta_orgs", beta, s.user.id, "Sparky beta accounts changed")
    if args.get("mode") and args["mode"] != mode:
        if args["mode"] not in ("admins", "beta", "all"):
            raise ToolError('mode is "admins", "beta" or "all".')
        mode = args["mode"]
        await settings_store.set_value(s.db, "sparky_access", mode, s.user.id, f"Sparky access set to {mode}")
        changed = True
    if changed:
        await s.db.commit()
    names = {str(o.id): o.name for o in (await s.db.execute(
        select(Organization).where(Organization.id.in_([uuid.UUID(x) for x in beta])))).scalars()} if beta else {}
    return {"mode": mode, "beta_accounts": [{"id": x, "name": names.get(x)} for x in beta], "changed": changed,
            "meaning": {"admins": "Only BlackSync staff see Sparky.",
                        "beta": "Staff and the beta accounts listed see Sparky.",
                        "all": "Every account sees Sparky."}[mode]}


@admin_tool("admin_sparky_check", "Test Sparky",
            """Runs Sparky's self-check in one account: about 11 real one-message chats against the real model (call
review, pricing, daily report, meetings, staying on topic, ignoring instructions hidden in data, test calls,
buying, follow-up emails, editing an opening line). Lookups run for real (read-only); anything that would change the
account stops at its approval card and is never approved, so nothing is changed, sent, bought or dialed. Returns
pass/fail per case with the tools used, the approval card and the reply. Takes a minute or two.""",
            {"account_id": {"type": "string", "description": "The account to run it in (from admin_list_accounts)."},
             "only": {"type": "array", "items": {"type": "string"}, "description": "Only these case names."}},
            ["account_id"])
async def admin_sparky_check(s: Session, args: dict) -> dict:
    from app.routers.sparky import run_eval

    org = await _org(s, args)
    ctx = Context(user=s.user, org=org, role="superadmin")
    only = [str(x) for x in args.get("only") or []] or None
    return await run_eval(s.db, ctx, only)


@admin_tool("admin_sort_demo_agents", "Sort demo agents into the Demos folder",
            """Splits an account's agents into the ones really working and the demo / test ones, and (with apply=true)
moves the demo ones into the Agents page's Demos folder. An agent stays in the main list if, in the last `days` days
(default 14), it made or took real phone calls (browser tests don't count), or it's on a running campaign, or it
answers a phone number. keep_ids always stay; demo_ids always move. Only where the agent is listed changes: nothing
is paused, edited or deleted, and "Move out of Demos" puts one back. Without apply it only shows the split.""",
            {"account_id": STR, "days": {"type": "integer", "minimum": 1, "maximum": 90},
             "apply": {"type": "boolean"},
             "keep_ids": {"type": "array", "items": {"type": "string"}},
             "demo_ids": {"type": "array", "items": {"type": "string"}}},
            ["account_id"], read_only=False)
async def admin_sort_demo_agents(s: Session, args: dict) -> dict:
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import or_

    from app.models.agent import Agent
    from app.models.billing import PhoneNumber
    from app.models.call_log import CallLog
    from app.models.campaign import Campaign

    org = await _org(s, args)
    days = _int(args, "days", 14, 1, 90)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    keep_ids = {str(x) for x in args.get("keep_ids") or []}
    demo_ids = {str(x) for x in args.get("demo_ids") or []}
    agents = (await s.db.execute(select(Agent).where(Agent.org_id == org.id))).scalars().all()
    calls = dict((await s.db.execute(
        select(CallLog.agent_id, func.count()).where(
            CallLog.org_id == org.id, CallLog.agent_id.isnot(None), CallLog.started_at >= since,
            or_(CallLog.call_type.is_(None), CallLog.call_type != "web"))
        .group_by(CallLog.agent_id))).all())
    running = set((await s.db.execute(select(Campaign.agent_id).where(
        Campaign.org_id == org.id, Campaign.status == "running", Campaign.agent_id.isnot(None)))).scalars())
    inbound = set((await s.db.execute(select(PhoneNumber.inbound_agent_id).where(
        PhoneNumber.org_id == org.id, PhoneNumber.status == "active",
        PhoneNumber.inbound_agent_id.isnot(None)))).scalars())
    keep, demo = [], []
    for a in agents:
        reasons = []
        if calls.get(a.id):
            reasons.append(f"{calls[a.id]} phone calls in {days} days")
        if a.id in running:
            reasons.append("on a running campaign")
        if a.id in inbound:
            reasons.append("answers a phone number")
        if str(a.id) in keep_ids:
            reasons.append("kept by hand")
        row = {"id": str(a.id), "name": a.name, "status": a.status, "folder": a.folder or ""}
        if str(a.id) in demo_ids or not reasons:
            demo.append({**row, "why": "moved by hand" if str(a.id) in demo_ids else "no real activity"})
        else:
            keep.append({**row, "why": ", ".join(reasons)})
    moved = 0
    if args.get("apply"):
        want = {d["id"] for d in demo}
        for a in agents:
            new = "demo" if str(a.id) in want else None
            if (a.folder or None) != new:
                a.folder = new
                moved += 1
        await s.db.commit()
    return {"account": org.name, "days": days, "applied": bool(args.get("apply")), "changed": moved,
            "main_list": sorted(keep, key=lambda r: r["name"].lower()),
            "demos": sorted(demo, key=lambda r: r["name"].lower())}
