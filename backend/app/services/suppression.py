"""
Do-Not-Call and per-contact limits, enforced on the phone number across the whole account.

A do-not-call request is about a person's number, not one contact record: the same number can sit on several
contacts (two campaigns, a CSV import and a CRM import, a contact's second number). So before any outbound dial the
number is checked against every do-not-call signal in the account: a contact marked do-not-call that has the number
(as its main number or any other), the number itself marked do-not-call on a contact, or a past call to it that ended
with a do-not-call request. A hit blocks the dial everywhere: every campaign, queued retries, Radar launches, manual
calls and contacts imported later.

The per-contact call cap (Organization.max_dials_per_contact) counts every outbound dial to the contact that reached
the carrier, in any campaign and on any of its numbers, so "try other numbers" retries can't run past it.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy import String, cast, func, or_, select, update

from app.models.call_log import CallLog
from app.models.lead import Lead
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)


def _lead_numbers(lead) -> set[str]:
    out = {normalize_phone(getattr(lead, "phone", "") or "")}
    for p in getattr(lead, "phones", None) or []:
        if isinstance(p, dict) and p.get("number"):
            out.add(normalize_phone(p["number"]))
    return {n for n in out if n}


async def suppressed(db, org_id, numbers) -> set[str]:
    """Which of these numbers are do-not-call anywhere in the account."""
    nums = {normalize_phone(n) for n in numbers if n}
    nums.discard("")
    if not nums:
        return set()
    hit: set[str] = set()
    calls = (await db.execute(select(CallLog.to_phone, CallLog.from_phone, CallLog.call_type).where(
        CallLog.org_id == org_id, CallLog.outcome == "do_not_call",
        or_(CallLog.to_phone.in_(nums), CallLog.from_phone.in_(nums))))).all()
    for to, frm, kind in calls:
        hit.add(normalize_phone(frm if kind == "inbound" else to))
    likes = [cast(Lead.phones, String).like(f'%"{n}"%') for n in nums]
    leads = (await db.execute(select(Lead).where(Lead.org_id == org_id, or_(Lead.phone.in_(nums), *likes))))\
        .scalars().all()
    for lead in leads:
        if lead.do_not_call:
            hit |= _lead_numbers(lead) & nums
        for p in lead.phones or []:
            if isinstance(p, dict) and p.get("status") == "do_not_call":
                hit.add(normalize_phone(p.get("number") or ""))
    return hit & nums


async def suppress_number(db, org_id, number: str) -> int:
    """Mark every contact in the account that has this number as do-not-call, and drop their queued retries.
    Returns how many contacts changed. Caller commits."""
    n = normalize_phone(number or "")
    if not n:
        return 0
    rows = (await db.execute(select(Lead).where(
        Lead.org_id == org_id, or_(Lead.phone == n, cast(Lead.phones, String).like(f'%"{n}"%'))))).scalars().all()
    changed = 0
    for lead in rows:
        if n not in _lead_numbers(lead):
            continue
        if not lead.do_not_call:
            changed += 1
        lead.do_not_call = True
        lead.next_attempt_at = None
    if changed:
        log.info("number_suppressed", org_id=str(org_id), contacts=changed)
    return changed


async def dials_to_contact(db, lead_id) -> int:
    """Outbound dials to this contact that reached the carrier (any campaign, any of its numbers)."""
    return int((await db.execute(select(func.count()).select_from(CallLog).where(
        CallLog.lead_id == lead_id, CallLog.call_type == "outbound", CallLog.status != "failed"))).scalar_one())


async def dial_block(db, org, lead, number: str | None) -> str | None:
    """Why this dial must not happen ("dnc" / "cap"), or None. Marks the contact so it isn't picked again."""
    target = number or getattr(lead, "phone", None)
    if target and await suppressed(db, org.id if hasattr(org, "id") else org, [target]):
        if lead is not None:
            lead.do_not_call = True
            lead.next_attempt_at = None
        return "dnc"
    cap = getattr(org, "max_dials_per_contact", None)
    if lead is not None and cap and await dials_to_contact(db, lead.id) >= cap:
        return "cap"
    return None


async def mark_imported(db, org_id, leads) -> int:
    """Contacts just imported whose number is already do-not-call in the account: mark them so too."""
    nums = set()
    for lead in leads:
        nums |= _lead_numbers(lead)
    bad = await suppressed(db, org_id, nums)
    n = 0
    for lead in leads:
        if not lead.do_not_call and _lead_numbers(lead) & bad:
            lead.do_not_call, n = True, n + 1
    return n


def _uuid(v):
    return v if isinstance(v, uuid.UUID) else uuid.UUID(str(v))
