"""
Admin portal (super-admins only) — every sub-account on the platform:
create accounts, add calling credits, manage logins, and open an account
to work inside it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.models.account import CreditTransaction, Membership, Organization, User
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.routers.account import create_invite, credit_tx_to_dict, team_payload
from app.routers.auth import org_to_dict, user_to_dict
from app.config import settings
from app.services import clerk
from app.services.accounts import create_organization
from app.services.auth import (
    ADMIN_COOKIE, ADMIN_TTL_S, AdminDep, DbDep, SuperadminDep, admin_unlocked, check_admin_password,
    create_admin_token, generate_password, hash_password, normalize_email,
)

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"])


class UnlockBody(BaseModel):
    password: str


@router.get("/lock")
async def lock_status(request: Request, user: SuperadminDep):
    return {"unlocked": admin_unlocked(request, user)}


@router.post("/unlock")
async def unlock(body: UnlockBody, request: Request, response: Response, user: SuperadminDep):
    """Platform admins enter the admin password to open the portal on this browser."""
    check_admin_password(user, body.password)
    https = (request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
             or request.headers.get("origin", "").startswith("https://"))
    response.set_cookie(ADMIN_COOKIE, create_admin_token(user), max_age=ADMIN_TTL_S, httponly=True,
                        samesite="strict", secure=https, path="/")
    log.info("admin_unlocked", user_id=str(user.id))
    return {"unlocked": True}


@router.post("/lock")
async def lock(response: Response):
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return {"unlocked": False}


class OrgCreate(BaseModel):
    name: str
    owner_first_name: str = ""
    owner_last_name: str = ""
    owner_email: str
    owner_phone: str = ""
    # Leave empty to generate one (shown once) — or send an invite link instead.
    password: str = ""
    send_invite: bool = False
    credits: int = Field(default=0, ge=0, le=1_000_000)
    # Lead-lookup credits (separate from calling credits).
    lead_credits: int = Field(default=0, ge=0, le=1_000_000)


class OrgPatch(BaseModel):
    name: str | None = None
    status: str | None = None
    unlimited_credits: bool | None = None
    # Lead Finder on/off.
    lead_finder_enabled: bool | None = None
    lead_credits_unlimited: bool | None = None
    # Flash-family models available to this account's agents.
    models_unlocked: bool | None = None
    # Call brain step 1: this account's fact card goes into its call prompts.
    fact_card_enabled: bool | None = None


class LeadCreditGrant(BaseModel):
    amount: int = Field(ge=-1_000_000, le=1_000_000)
    note: str = Field(default="", max_length=500)


class CreditGrant(BaseModel):
    amount: int = Field(ge=-1_000_000, le=1_000_000)
    note: str = ""


class AdminInvite(BaseModel):
    email: str
    role: str = "member"


async def _clerk_login(email: str, password: str, first: str, last: str,
                       reset_existing: bool = False) -> tuple[str, bool]:
    """A Clerk login for this email: created with the password, or the existing one (whose
    password is only replaced when resetting). Returns (clerk user id, created)."""
    try:
        existing = await clerk.find_user_by_email(email)
        if existing:
            if reset_existing:
                await clerk.set_password(existing["id"], password)
            return existing["id"], reset_existing
        created = await clerk.create_user(email, password, first, last)
        return created["id"], True
    except clerk.ClerkError as exc:
        raise HTTPException(status_code=502, detail=f"Clerk: {exc}")


async def _org_or_404(db, org_id: uuid.UUID) -> Organization:
    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    return org


async def _usage_by_org(db, since: datetime) -> dict:
    rows = (await db.execute(
        select(CallLog.org_id, func.count(), func.coalesce(func.sum(CallLog.duration_seconds), 0),
               func.coalesce(func.sum(CallLog.credits_charged), 0))
        .where(CallLog.started_at >= since).group_by(CallLog.org_id)
    )).all()
    return {r[0]: {"calls": r[1], "minutes": round(int(r[2] or 0) / 60, 1), "credits_used": int(r[3] or 0)}
            for r in rows}


async def _counts(db, column) -> dict:
    rows = (await db.execute(select(column, func.count()).group_by(column))).all()
    return {r[0]: r[1] for r in rows}


@router.get("/overview")
async def platform_overview(_: AdminDep, db: DbDep):
    since = datetime.now(timezone.utc) - timedelta(days=30)
    orgs = (await db.execute(select(func.count()).select_from(Organization))).scalar_one()
    users = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    calls, seconds = (await db.execute(
        select(func.count(), func.coalesce(func.sum(CallLog.duration_seconds), 0)).where(CallLog.started_at >= since)
    )).one()
    used = (await db.execute(select(func.coalesce(func.sum(-CreditTransaction.amount), 0)).where(
        CreditTransaction.kind == "usage", CreditTransaction.created_at >= since))).scalar_one()
    outstanding = (await db.execute(select(func.coalesce(func.sum(Organization.credits_balance), 0)).where(
        Organization.unlimited_credits.is_(False)))).scalar_one()
    return {"accounts": orgs, "users": users, "calls_30d": calls, "minutes_30d": round(int(seconds or 0) / 60, 1),
            "credits_used_30d": int(used or 0), "credits_outstanding": int(outstanding or 0)}


@router.get("/call-review")
async def call_review(_: AdminDep, db: DbDep, hours: int = Query(0, ge=0, le=24 * 14),
                      org_id: uuid.UUID | None = None):
    """The nightly call review (hours=0), or a fresh one for the last `hours`. Read-only."""
    from app.services import call_review as cr

    if not hours and not org_id:
        saved = await cr.latest_report(db)
        if saved:
            return saved
    return await cr.build_report(db, hours=hours or 24, org_id=org_id)


@router.get("/orgs")
async def list_orgs(_: AdminDep, db: DbDep, q: str = ""):
    orgs = (await db.execute(select(Organization).order_by(Organization.created_at.desc()))).scalars().all()
    from app.models.billing import BillingSubscription, PhoneNumber
    from app.services.billing import catalog

    usage = await _usage_by_org(db, datetime.now(timezone.utc) - timedelta(days=30))
    all_time = await _usage_by_org(db, datetime(1970, 1, 1, tzinfo=timezone.utc))
    numbers = {r[0]: r[1] for r in (await db.execute(
        select(PhoneNumber.org_id, func.count()).where(PhoneNumber.status == "active").group_by(PhoneNumber.org_id))).all()}
    members = await _counts(db, Membership.org_id)
    agents = await _counts(db, Agent.org_id)
    leads = await _counts(db, Lead.org_id)
    owners = {
        m.org_id: u for m, u in (await db.execute(
            select(Membership, User).join(User, User.id == Membership.user_id)
            .where(Membership.role == "owner").order_by(Membership.created_at.desc())
        )).all()
    }
    last_call = dict((await db.execute(
        select(CallLog.org_id, func.max(CallLog.started_at)).group_by(CallLog.org_id))).all())
    subs = {r.org_id: r for r in (await db.execute(select(BillingSubscription))).scalars()}
    needle = q.strip().lower()
    out = []
    for o in orgs:
        owner = owners.get(o.id)
        # Search matches the account name or the owner's email.
        if needle and needle not in (o.name or "").lower() and not (owner and needle in (owner.email or "").lower()):
            continue
        sub = subs.get(o.id)
        plan = (catalog.PLANS.get(sub.plan_key or "", {}).get("name") or sub.plan_key) \
            if sub and sub.status in ("active", "trialing", "past_due") else None
        lc = last_call.get(o.id)
        out.append({
            "plan": plan,
            "plan_status": sub.status if sub else None,
            "last_call_at": (lc.replace(tzinfo=timezone.utc) if lc and lc.tzinfo is None else lc).isoformat() if lc else None,
            **org_to_dict(o),
            "owner": {"name": owner.full_name, "email": owner.email} if owner else None,
            "members": members.get(o.id, 0),
            "agents": agents.get(o.id, 0),
            "contacts": leads.get(o.id, 0),
            "usage_30d": usage.get(o.id, {"calls": 0, "minutes": 0, "credits_used": 0}),
            "all_time": all_time.get(o.id, {"calls": 0, "minutes": 0, "credits_used": 0}),
            "phone_numbers": numbers.get(o.id, 0),
            "lookup_balance_cents": o.lookup_balance_cents or 0,
        })
    return {"orgs": out}


@router.post("/orgs", status_code=201)
async def create_org(body: OrgCreate, request: Request, admin: AdminDep, db: DbDep, parent_org_id: uuid.UUID | None = None):
    """New sub-account with its owner login. The owner either gets a password (generated
    if not given, returned once) or an invite link to set their own."""
    email = normalize_email(body.owner_email)
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Enter a valid owner email.")
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Enter the company name.")
    if body.password and len(body.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    if parent_org_id:
        from app.models.account_tree import AccountParent
        from app.services.account_tree import check_child_depth
        parent = await db.scalar(select(Organization).where(Organization.id == parent_org_id).with_for_update())
        if not parent:
            raise HTTPException(404, "Parent account not found")
        await check_child_depth(db, parent_org_id)
    org = await create_organization(db, body.name, credits=body.credits, created_by=admin.id)
    if parent_org_id:
        db.add(AccountParent(org_id=org.id, parent_org_id=parent_org_id))
        await db.flush()
    if body.lead_credits:
        from app.services import lead_finder as lf

        await lf.grant_credits(db, org, body.lead_credits, "Starting lookup credits", admin.id)
    result: dict = {}
    existing = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if existing:
        db.add(Membership(user_id=existing.id, org_id=org.id, role="owner"))
        await db.commit()
        result["owner_status"] = "existing_user_added"
    elif body.send_invite:
        await db.commit()
        invite = await create_invite(db, request, org, admin, email, "owner")
        result.update(owner_status="invited", invite_url=invite["invite_url"], emailed=invite["emailed"])
    else:
        password = body.password or generate_password()
        clerk_id, clerk_created = None, True
        if settings.clerk_enabled:
            # The owner signs in through Clerk, so their login (and password) lives there.
            clerk_id, clerk_created = await _clerk_login(email, password, body.owner_first_name.strip(),
                                                         body.owner_last_name.strip())
        owner = User(
            id=uuid.uuid4(), email=email, first_name=body.owner_first_name.strip(),
            last_name=body.owner_last_name.strip(), phone=body.owner_phone.strip(),
            password_hash="" if settings.clerk_enabled else hash_password(password),
            clerk_user_id=clerk_id, active_org_id=org.id,
        )
        db.add(owner)
        await db.flush()
        db.add(Membership(user_id=owner.id, org_id=org.id, role="owner"))
        await db.commit()
        if clerk_created:
            result.update(owner_status="created", temporary_password=None if body.password else password)
        else:
            result["owner_status"] = "existing_user_added"
    log.info("admin_created_org", org_id=str(org.id), by=str(admin.id))
    await db.refresh(org)
    return {**org_to_dict(org), **result, "login_email": email}


@router.get("/orgs/{org_id}")
async def get_org(org_id: uuid.UUID, _: AdminDep, db: DbDep):
    org = await _org_or_404(db, org_id)
    since = datetime.now(timezone.utc) - timedelta(days=30)
    usage = (await _usage_by_org(db, since)).get(org.id, {"calls": 0, "minutes": 0, "credits_used": 0})
    all_time = (await db.execute(select(func.count(), func.coalesce(func.sum(CallLog.duration_seconds), 0))
                                 .where(CallLog.org_id == org.id))).one()
    ledger = (await db.execute(
        select(CreditTransaction).where(CreditTransaction.org_id == org.id)
        .order_by(CreditTransaction.created_at.desc()).limit(100)
    )).scalars().all()
    count = lambda model: select(func.count()).select_from(model).where(model.org_id == org.id)  # noqa: E731
    return {
        **org_to_dict(org),
        **(await team_payload(db, org.id)),
        "usage_30d": usage,
        "all_time": {"calls": all_time[0], "minutes": round(int(all_time[1] or 0) / 60, 1)},
        "agents": (await db.execute(count(Agent))).scalar_one(),
        "campaigns": (await db.execute(count(Campaign))).scalar_one(),
        "contacts": (await db.execute(count(Lead))).scalar_one(),
        "transactions": [credit_tx_to_dict(t) for t in ledger],
    }


@router.patch("/orgs/{org_id}")
async def update_org(org_id: uuid.UUID, body: OrgPatch, _: AdminDep, db: DbDep):
    org = await _org_or_404(db, org_id)
    if body.name is not None and body.name.strip():
        org.name = body.name.strip()[:255]
    if body.status is not None:
        if body.status not in ("active", "suspended"):
            raise HTTPException(status_code=400, detail="Status must be active or suspended.")
        org.status = body.status
    if body.unlimited_credits is not None:
        org.unlimited_credits = body.unlimited_credits
    if body.lead_finder_enabled is not None:
        org.lead_finder_enabled = body.lead_finder_enabled
    if body.lead_credits_unlimited is not None:
        org.lead_credits_unlimited = body.lead_credits_unlimited
    if body.models_unlocked is not None:
        org.models_unlocked = body.models_unlocked
    if body.fact_card_enabled is not None:
        org.fact_card_enabled = body.fact_card_enabled
        log.info("fact_card_switch", org_id=str(org.id), enabled=body.fact_card_enabled)
    await db.commit()
    return org_to_dict(org)


class OrgDelete(BaseModel):
    # Typed by the admin to confirm; must match the account name exactly.
    confirm_name: str


@router.delete("/orgs/{org_id}")
async def delete_org(org_id: uuid.UUID, body: OrgDelete, admin: AdminDep, db: DbDep):
    """Permanently delete an account and everything in it (agents, contacts, calls, billing records…).
    Logins stay (they're shared across accounts); someone left without an account sees onboarding."""
    from sqlalchemy import delete, update

    from app.database import Base
    from app.models.billing import BillingSubscription, PhoneNumber
    from app.models.calendar import CalendarConnection
    from app.services import google_calendar as gcal

    org = await _org_or_404(db, org_id)
    from app.models.account_tree import AccountParent
    await db.refresh(org, with_for_update=True)
    if await db.scalar(select(AccountParent.org_id).where(AccountParent.parent_org_id == org_id).limit(1)):
        raise HTTPException(409, "This account has child accounts. Remove or resolve them individually first.")

    if body.confirm_name.strip() != org.name:
        raise HTTPException(status_code=400, detail="Type the account name exactly to confirm.")
    house = (await db.execute(select(Organization).order_by(Organization.created_at).limit(1))).scalar_one_or_none()
    if house and house.id == org.id:
        raise HTTPException(status_code=409, detail="The main BlackSync account can't be deleted.")
    sub = await db.get(BillingSubscription, org.id)
    if sub and sub.status in ("active", "trialing", "past_due"):
        raise HTTPException(status_code=409, detail="This account has a live subscription. Cancel it in Stripe first, then delete the account.")
    numbers = (await db.execute(select(func.count()).select_from(PhoneNumber)
                                .where(PhoneNumber.org_id == org.id, PhoneNumber.status == "active"))).scalar_one()
    if numbers:
        raise HTTPException(status_code=409, detail=f"This account still has {numbers} phone number{'s' if numbers != 1 else ''}. "
                                                    "Release or reassign them first so they don't keep billing in Twilio.")
    from app.models.number_registration import NumberRegistration
    from sqlalchemy import or_
    pending_identity = (await db.execute(select(NumberRegistration.id).where(
        NumberRegistration.org_id == org.id, NumberRegistration.status != "removed",
        or_(NumberRegistration.submission_intent_at.is_not(None), NumberRegistration.request_id.is_not(None))).limit(1))).first()
    if pending_identity:
        raise HTTPException(status_code=409, detail="Caller ID cleanup is pending. Finish carrier deregistration before deleting this account.")
    conn = await db.get(CalendarConnection, org.id)
    if conn:
        await gcal.revoke(conn)

    name, counts = org.name, {}
    for col in ("agents", "leads", "call_logs", "campaigns", "memberships"):
        tbl = Base.metadata.tables[col]
        counts[col] = (await db.execute(select(func.count()).select_from(tbl).where(tbl.c.org_id == org.id))).scalar_one()
    # Every table that holds this account's rows, children first — doesn't rely on database cascades.
    await db.execute(update(User).where(User.active_org_id == org.id).values(active_org_id=None))
    for tbl in reversed(Base.metadata.sorted_tables):
        if "org_id" in tbl.c and tbl.name != "organizations":
            await db.execute(delete(tbl).where(tbl.c.org_id == org.id))
    await db.execute(delete(Organization).where(Organization.id == org.id))
    await db.commit()
    log.warning("org_deleted", org_id=str(org_id), name=name, by=str(admin.id), **counts)
    return {"deleted": True, "name": name, "removed": counts}


@router.post("/orgs/{org_id}/credits")
async def grant_credits(org_id: uuid.UUID, body: CreditGrant, admin: AdminDep, db: DbDep):
    """Add (or with a negative amount, remove) calling credits. Audited; never takes the balance below zero."""
    from app.models.billing import BillingAudit
    from app.services.billing.credits import add_lot, consume

    if body.amount == 0:
        raise HTTPException(status_code=400, detail="Enter a non-zero amount.")
    org = await _org_or_404(db, org_id)
    await db.refresh(org, ["credits_balance"])
    before = org.credits_balance or 0
    reason = body.note.strip() or ("Credits added" if body.amount > 0 else "Credits removed")
    if body.amount > 0:
        await add_lot(db, org, body.amount, source="grant", kind="grant", note=reason, created_by=admin.id)
    else:
        await consume(db, org, -body.amount, kind="adjustment", note=reason, created_by=admin.id)
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="calling_credits", previous=str(before),
                        adjustment=f"{(org.credits_balance or 0) - before:+d}", new=str(org.credits_balance), reason=reason))
    await db.commit()
    tx = (await db.execute(select(CreditTransaction).where(CreditTransaction.org_id == org.id)
                           .order_by(CreditTransaction.created_at.desc()).limit(1))).scalar_one_or_none()
    log.info("admin_credits", org_id=str(org.id), amount=body.amount, by=str(admin.id))
    return {"balance": org.credits_balance, "transaction": credit_tx_to_dict(tx) if tx else None}


class SummaryEmail(BaseModel):
    period: str = "7d"  # today | 7d | 30d
    recipients: list[str] = Field(default_factory=list, max_length=10)
    note: str = Field(default="", max_length=600)


async def _summary_recipients(db, org_id: uuid.UUID) -> list[str]:
    rows = (await db.execute(select(User.email).join(Membership, Membership.user_id == User.id)
                             .where(Membership.org_id == org_id, Membership.role.in_(("owner", "admin")))
                             .order_by(Membership.created_at))).scalars().all()
    return [e for e in rows if e]


@router.get("/orgs/{org_id}/summary-email")
async def preview_summary_email(org_id: uuid.UUID, admin: AdminDep, db: DbDep, period: str = "7d", note: str = ""):
    """What the account's summary email would say for this period, and who it would go to. Sends nothing."""
    from app.services import account_summary

    if period not in account_summary.PERIODS:
        raise HTTPException(status_code=400, detail="Pick today, 7 days or 30 days.")
    org = await _org_or_404(db, org_id)
    s = await account_summary.stats(db, org.id, period)
    mail = account_summary.render(org.name or "Your account", s, note)
    return {"stats": s, "subject": mail["subject"], "html": mail["html"],
            "default_recipients": await _summary_recipients(db, org.id)}


@router.post("/orgs/{org_id}/summary-email")
async def send_summary_email(org_id: uuid.UUID, body: SummaryEmail, admin: AdminDep, db: DbDep):
    """Send the account its calling summary now. Only ever sent when an admin asks."""
    import re

    from app.services import account_summary
    from app.services.email import email_enabled

    if body.period not in account_summary.PERIODS:
        raise HTTPException(status_code=400, detail="Pick today, 7 days or 30 days.")
    org = await _org_or_404(db, org_id)
    to = [r.strip().lower() for r in body.recipients if r.strip()] or await _summary_recipients(db, org.id)
    to = list(dict.fromkeys(to))
    bad = [r for r in to if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", r)]
    if bad:
        raise HTTPException(status_code=400, detail=f"Not an email address: {bad[0]}")
    if not to:
        raise HTTPException(status_code=400, detail="Add at least one email address.")
    if not email_enabled():
        raise HTTPException(status_code=503, detail="Email sending isn't set up on the platform.")
    out = await account_summary.send(db, org, body.period, to, body.note)
    log.info("admin_summary_email", org_id=str(org.id), period=body.period, sent=len(out["sent"]), by=str(admin.id))
    if not out["sent"]:
        raise HTTPException(status_code=502, detail="The email provider didn't accept the message. Try again.")
    return {"sent": out["sent"], "failed": out["failed"], "subject": out["subject"]}


class CallRefund(BaseModel):
    credits: float | None = Field(default=None, gt=0, le=100000)  # None: the rest of what the call cost
    note: str = Field(default="", max_length=300)


@router.post("/calls/{call_id}/refund")
async def refund_call_credits(call_id: uuid.UUID, body: CallRefund, admin: AdminDep, db: DbDep):
    """Give an account back the credits a call used (all of it by default, or part). Audited; shows in the
    account's credit history and on the call."""
    from app.models.billing import BillingAudit
    from app.models.call_log import CallLog
    from app.services.billing.credits import call_cost_milli, call_refunded_milli, exact_balance_milli, refund_call

    call = await db.get(CallLog, call_id)
    if call is None or call.org_id is None:
        raise HTTPException(status_code=404, detail="Call not found")
    org = await _org_or_404(db, call.org_id)
    left = call_cost_milli(call) - call_refunded_milli(call)
    if left <= 0:
        raise HTTPException(status_code=400, detail="Nothing left to refund on this call.")
    want = left if body.credits is None else round(body.credits * 1000)
    if want > left:
        raise HTTPException(status_code=400, detail=f"This call has {left / 1000:g} credits left to refund.")
    before = exact_balance_milli(org)
    done = await refund_call(db, org, call, want, note=body.note.strip(), created_by=admin.id)
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="call_refund", previous=f"{before / 1000:g}",
                        adjustment=f"+{done / 1000:g}", new=f"{exact_balance_milli(org) / 1000:g}",
                        reason=(body.note.strip() or "Call refund") + f" (call {call.id})"))
    await db.commit()
    return {"refunded": done / 1000, "call_refunded": call_refunded_milli(call) / 1000,
            "balance": exact_balance_milli(org) / 1000}


@router.post("/orgs/{org_id}/invites", status_code=201)
async def invite_to_org(org_id: uuid.UUID, body: AdminInvite, request: Request, admin: AdminDep, db: DbDep):
    org = await _org_or_404(db, org_id)
    return await create_invite(db, request, org, admin, body.email, body.role)


@router.post("/users/{user_id}/reset-password")
async def reset_password(user_id: uuid.UUID, admin: AdminDep, db: DbDep):
    """Set a new random password (returned once) and sign the user out everywhere."""
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    password = generate_password()
    if settings.clerk_enabled:
        if user.clerk_user_id:
            try:
                await clerk.set_password(user.clerk_user_id, password)
            except clerk.ClerkError as exc:
                raise HTTPException(status_code=502, detail=f"Clerk: {exc}")
        else:
            user.clerk_user_id, _ = await _clerk_login(user.email, password, user.first_name, user.last_name,
                                                       reset_existing=True)
    else:
        user.password_hash = hash_password(password)
    user.session_version += 1
    await db.commit()
    log.info("admin_reset_password", user_id=str(user.id), by=str(admin.id))
    return {"email": user.email, "temporary_password": password}


@router.get("/users")
async def list_users(_: AdminDep, db: DbDep):
    rows = (await db.execute(
        select(User, Membership, Organization)
        .outerjoin(Membership, Membership.user_id == User.id)
        .outerjoin(Organization, Organization.id == Membership.org_id)
        .order_by(User.created_at.desc())
    )).all()
    users: dict = {}
    for u, m, o in rows:
        entry = users.setdefault(u.id, {**user_to_dict(u), "last_login_at": u.last_login_at.isoformat()
                                        if u.last_login_at else None, "accounts": []})
        if m and o:
            entry["accounts"].append({"org_id": str(o.id), "org_name": o.name, "role": m.role})
    return {"users": list(users.values())}


# ── Internal Agent Playbook Library ───────────────────────────────────────────
# Reference scripts that teach the agent generator what "production quality" means.
# Admin-only: customers never see them, and the generator only reads the pattern card.


class PlaybookPatch(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    tags: dict | None = None
    active: bool | None = None
    # Roll back (or forward) to an existing version.
    current_version: int | None = Field(default=None, ge=1)


class PlaybookVersionCreate(BaseModel):
    patterns: str = Field(min_length=50, max_length=30000)
    private_terms: list[str] = Field(default_factory=list, max_length=100)
    # Defaults to the current version's original script.
    original_text: str | None = Field(default=None, max_length=200000)
    note: str = Field(default="", max_length=500)


class PlaybookCreate(PlaybookVersionCreate):
    slug: str = Field(pattern=r"^[a-z][a-z0-9_]{2,79}$")
    title: str = Field(min_length=2, max_length=255)
    tags: dict = Field(default_factory=dict)


_TAG_KEYS = ("verticals", "directions", "goals", "styles")


def _clean_tags(tags: dict) -> dict:
    out = {}
    for k in _TAG_KEYS:
        vals = tags.get(k) or []
        if not isinstance(vals, list):
            raise HTTPException(status_code=400, detail=f"tags.{k} must be a list")
        out[k] = sorted({str(v).strip().lower()[:40] for v in vals if str(v).strip()})[:30]
    return out


def _version_dict(v, full: bool = False) -> dict:
    d = {"version": v.version, "note": v.note, "private_terms": v.private_terms or [],
         "created_at": v.created_at.isoformat() if v.created_at else None,
         "original_chars": len(v.original_text or ""), "pattern_chars": len(v.patterns or "")}
    if full:
        d.update(original_text=v.original_text, patterns=v.patterns)
    return d


async def _playbook(db, playbook_id: uuid.UUID):
    from app.models.playbook import Playbook

    pb = await db.get(Playbook, playbook_id)
    if not pb:
        raise HTTPException(status_code=404, detail="Playbook not found")
    return pb


async def _playbook_payload(db, pb) -> dict:
    from app.models.playbook import PlaybookVersion

    versions = (await db.execute(select(PlaybookVersion).where(PlaybookVersion.playbook_id == pb.id)
                                 .order_by(PlaybookVersion.version.desc()))).scalars().all()
    current = next((v for v in versions if v.version == pb.current_version), None)
    return {"id": str(pb.id), "slug": pb.slug, "title": pb.title, "tags": pb.tags or {}, "active": pb.active,
            "current_version": pb.current_version, "updated_at": pb.updated_at.isoformat() if pb.updated_at else None,
            "current": _version_dict(current, full=True) if current else None,
            "versions": [_version_dict(v) for v in versions]}


@router.get("/playbooks")
async def list_playbooks(_: AdminDep, db: DbDep):
    from app.models.playbook import Playbook

    rows = (await db.execute(select(Playbook).order_by(Playbook.title))).scalars().all()
    return {"playbooks": [{"id": str(p.id), "slug": p.slug, "title": p.title, "tags": p.tags or {},
                           "active": p.active, "current_version": p.current_version} for p in rows]}


@router.get("/playbooks/{playbook_id}")
async def get_playbook(playbook_id: uuid.UUID, _: AdminDep, db: DbDep):
    return await _playbook_payload(db, await _playbook(db, playbook_id))


@router.get("/playbooks/{playbook_id}/versions/{version}")
async def get_playbook_version(playbook_id: uuid.UUID, version: int, _: AdminDep, db: DbDep):
    from app.models.playbook import PlaybookVersion

    pb = await _playbook(db, playbook_id)
    v = (await db.execute(select(PlaybookVersion).where(PlaybookVersion.playbook_id == pb.id,
                                                        PlaybookVersion.version == version))).scalar_one_or_none()
    if not v:
        raise HTTPException(status_code=404, detail="Version not found")
    return _version_dict(v, full=True)


@router.patch("/playbooks/{playbook_id}")
async def update_playbook(playbook_id: uuid.UUID, body: PlaybookPatch, admin: AdminDep, db: DbDep):
    from app.models.playbook import PlaybookVersion

    pb = await _playbook(db, playbook_id)
    if body.title is not None:
        pb.title = body.title.strip() or pb.title
    if body.tags is not None:
        pb.tags = _clean_tags(body.tags)
    if body.active is not None:
        pb.active = body.active
    if body.current_version is not None:
        exists = (await db.execute(select(PlaybookVersion.id).where(
            PlaybookVersion.playbook_id == pb.id, PlaybookVersion.version == body.current_version))).first()
        if not exists:
            raise HTTPException(status_code=404, detail="Version not found")
        pb.current_version = body.current_version
    await db.commit()
    log.info("playbook_updated", playbook=pb.slug, by=str(admin.id))
    return await _playbook_payload(db, pb)


async def _add_version(db, pb, body: PlaybookVersionCreate, user_id, original_fallback: str) -> None:
    from app.models.playbook import PlaybookVersion

    last = (await db.execute(select(func.max(PlaybookVersion.version)).where(
        PlaybookVersion.playbook_id == pb.id))).scalar_one() or 0
    terms = sorted({t.strip() for t in body.private_terms if t and t.strip()})
    db.add(PlaybookVersion(playbook_id=pb.id, version=last + 1, original_text=body.original_text or original_fallback,
                           patterns=body.patterns.strip(), private_terms=terms, note=body.note.strip(),
                           created_by=user_id))
    pb.current_version = last + 1


@router.post("/playbooks/{playbook_id}/versions", status_code=201)
async def add_playbook_version(playbook_id: uuid.UUID, body: PlaybookVersionCreate, admin: AdminDep, db: DbDep):
    """Save edited patterns / private terms as a new version (older versions stay in the history)."""
    from app.models.playbook import PlaybookVersion

    pb = await _playbook(db, playbook_id)
    current = (await db.execute(select(PlaybookVersion).where(
        PlaybookVersion.playbook_id == pb.id, PlaybookVersion.version == pb.current_version))).scalar_one_or_none()
    await _add_version(db, pb, body, admin.id, current.original_text if current else "")
    await db.commit()
    log.info("playbook_version_added", playbook=pb.slug, version=pb.current_version, by=str(admin.id))
    return await _playbook_payload(db, pb)


@router.post("/playbooks", status_code=201)
async def create_playbook(body: PlaybookCreate, admin: AdminDep, db: DbDep):
    from app.models.playbook import Playbook

    if (await db.execute(select(Playbook.id).where(Playbook.slug == body.slug))).first():
        raise HTTPException(status_code=409, detail="A playbook with that slug already exists.")
    if not (body.original_text or "").strip():
        raise HTTPException(status_code=400, detail="Paste the original script.")
    pb = Playbook(slug=body.slug, title=body.title.strip(), tags=_clean_tags(body.tags), active=True, current_version=0)
    db.add(pb)
    await db.flush()
    await _add_version(db, pb, body, admin.id, "")
    await db.commit()
    log.info("playbook_created", playbook=pb.slug, by=str(admin.id))
    return await _playbook_payload(db, pb)



# ── Lead Finder usage ─────────────────────────────────────────────────────────


@router.get("/orgs/{org_id}/lead-finder")
async def org_lead_finder(org_id: uuid.UUID, _: AdminDep, db: DbDep):
    """Lookup credits, usage, provider cost and recent errors for one account. No contact details."""
    from app.models.lead_finder import LeadCreditTransaction, LookupBatch, PropertyLookup
    from app.services import lead_finder as lf

    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = (await db.execute(select(PropertyLookup.status, PropertyLookup.found, PropertyLookup.charged,
                                    PropertyLookup.batch_id).where(
        PropertyLookup.org_id == org.id, PropertyLookup.created_at >= since))).all()
    done = [r for r in rows if r.status == "completed"]
    errors = (await db.execute(select(PropertyLookup.error_code, PropertyLookup.error, PropertyLookup.created_at).where(
        PropertyLookup.org_id == org.id, PropertyLookup.status == "failed",
    ).order_by(PropertyLookup.created_at.desc()).limit(10))).all()
    ledger = (await db.execute(select(LeadCreditTransaction).where(LeadCreditTransaction.org_id == org.id)
                               .order_by(LeadCreditTransaction.created_at.desc()).limit(20))).scalars().all()
    batches = (await db.execute(select(func.count()).select_from(LookupBatch).where(
        LookupBatch.org_id == org.id, LookupBatch.status != "draft", LookupBatch.created_at >= since))).scalar_one()
    return {
        "enabled": lf.enabled(org),
        "credits": lf.credits_of(org),
        "unlimited": lf.unlimited(org),
        "last_30_days": {"lookups": len(done), "matches": sum(1 for r in done if r.found),
                         "cost": round(sum(r.charged or 0 for r in done), 2),
                         "failed": sum(1 for r in rows if r.status == "failed"), "bulk_files": batches},
        "ledger": [{"amount": t.amount, "balance_after": t.balance_after, "kind": t.kind, "note": t.note,
                    "at": t.created_at.isoformat() if t.created_at else None} for t in ledger],
        "recent_errors": [{"code": e.error_code, "message": e.error,
                           "at": e.created_at.isoformat() if e.created_at else None} for e in errors],
    }


@router.post("/orgs/{org_id}/lead-credits")
async def grant_lead_credits(org_id: uuid.UUID, body: LeadCreditGrant, admin: AdminDep, db: DbDep):
    """Add (or remove, with a negative amount) lead-lookup credits. Separate from calling credits."""
    from app.services import lead_finder as lf

    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    if body.amount == 0:
        raise HTTPException(status_code=400, detail="Enter a number of credits to add or remove.")
    balance = await lf.grant_credits(db, org, body.amount, body.note.strip() or ("Added by admin" if body.amount > 0 else "Removed by admin"), admin.id)
    log.info("lead_credits_granted", org_id=str(org.id), amount=body.amount, by=str(admin.id))
    return {"credits": balance}


# ── BlackSync Admin MCP connections (app/routers/admin_mcp.py) ─────────────


def _aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


@router.get("/ai-access")
async def ai_access(admin: AdminDep, db: DbDep):
    """The BlackSync Admin server URL, the admin's connections to it, and the latest admin actions."""
    from app.models.oauth import AdminMcpAction, OAuthToken
    from app.routers.oauth import admin_resource_url, is_admin_resource

    now = datetime.now(timezone.utc)
    rows = (await db.execute(select(OAuthToken).where(OAuthToken.user_id == admin.id, OAuthToken.revoked_at.is_(None))
                             .order_by(OAuthToken.created_at.desc()))).scalars().all()
    rows = [r for r in rows if is_admin_resource(r.resource)
            and (r.refresh_expires_at is None or _aware(r.refresh_expires_at) > now)]
    names = {o.id: o.name for o in (await db.execute(select(Organization).where(
        Organization.id.in_([r.admin_org_id for r in rows if r.admin_org_id])))).scalars()} if rows else {}
    actions = (await db.execute(select(AdminMcpAction).order_by(AdminMcpAction.created_at.desc()).limit(50))).scalars().all()
    iso = lambda d: _aware(d).isoformat() if d else None  # noqa: E731
    return {
        "server_url": admin_resource_url(),
        "connections": [{"id": str(r.id), "app": r.client_name or "AI assistant", "connected_at": iso(r.created_at),
                         "last_used_at": iso(r.last_used_at),
                         "account": names.get(r.admin_org_id) if r.admin_org_id else None} for r in rows],
        "actions": [{"id": str(a.id), "at": iso(a.created_at), "account": a.org_name or None, "tool": a.tool,
                     "changed": not a.read_only, "ok": a.ok, "error": a.error or None} for a in actions],
    }


@router.delete("/ai-access/{connection_id}", status_code=204)
async def disconnect_ai_access(connection_id: uuid.UUID, admin: AdminDep, db: DbDep):
    from app.models.oauth import OAuthToken
    from app.routers.oauth import is_admin_resource

    t = await db.get(OAuthToken, connection_id)
    if t is None or t.user_id != admin.id or t.revoked_at or not is_admin_resource(t.resource):
        raise HTTPException(status_code=404, detail="Connection not found")
    t.revoked_at = datetime.now(timezone.utc)
    await db.commit()
    log.warning("admin_mcp_disconnected", connection=str(t.id), by=str(admin.id))
    return Response(status_code=204)


# ── Hot calls across every account ───────────────────────────────────────────

# What a call's intent means for follow-up, best first.
HOT_GROUPS = {
    "booked": ("meeting_booked",),
    "hot": ("interested", "qualified", "information_requested", "transferred"),
    "callback": ("callback", "potential_follow_up"),
}
_HOT_LABELS = {
    "meeting_booked": "Meeting booked", "interested": "Interested", "qualified": "Qualified",
    "information_requested": "Wants info", "transferred": "Transferred", "callback": "Call back",
    "potential_follow_up": "Follow up later",
}
def _contact_company(lead: Lead | None) -> str:
    """Where the person is from: their company, else a business or property on file."""
    if lead is None:
        return ""
    if (lead.company or "").strip():
        return lead.company.strip()
    fields = lead.custom_fields or {}
    for key in ("company", "business", "business_name", "brokerage", "property_address", "address", "property"):
        if str(fields.get(key) or "").strip():
            return str(fields[key]).strip()
    return ""


@router.get("/hot-calls")
async def hot_calls(_: AdminDep, db: DbDep, days: int = 7, group: str = "all", org_id: str = "",
                    include_tests: bool = False, limit: int = 200):
    """Calls across every account where the transcript shows real intent (a meeting, interest, a callback or a
    follow-up), with who it was, where they're from and the words that show it. Newest first."""
    days = max(1, min(days, 90))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    outcomes = HOT_GROUPS.get(group) or tuple(o for g in HOT_GROUPS.values() for o in g)
    stmt = (select(CallLog, Lead, Organization, Agent)
            .join(Organization, Organization.id == CallLog.org_id)
            .outerjoin(Lead, Lead.id == CallLog.lead_id)
            .outerjoin(Agent, Agent.id == CallLog.agent_id)
            .where(CallLog.started_at >= since, CallLog.outcome.in_(outcomes))
            .order_by(CallLog.started_at.desc()).limit(max(1, min(limit, 500))))
    if not include_tests:
        stmt = stmt.where(CallLog.call_type != "web")
    if org_id:
        try:
            stmt = stmt.where(CallLog.org_id == uuid.UUID(org_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad account id")
    rows = (await db.execute(stmt)).all()
    items = []
    for call, lead, org, agent in rows:
        ra = call.response_analysis or {}
        data = call.extracted_data or {}
        quote = ra.get("next_action_quote") or ra.get("evidence_quote") or ""
        items.append({
            "id": str(call.id),
            "account": {"id": str(org.id), "name": org.name},
            "name": (lead.name if lead else None) or "Unknown caller",
            "company": _contact_company(lead),
            "phone": call.to_phone or (lead.phone if lead else None),
            "outcome": call.outcome,
            "label": _HOT_LABELS.get(call.outcome, call.outcome),
            "quote": quote[:300],
            "summary": (call.summary or "")[:500],
            "next_action": ra.get("next_action"),
            "timeline": ra.get("timeline"),
            "meeting_time": call.agreed_meeting_time,
            "booking_status": data.get("_booking_status"),
            "agent": agent.name if agent else None,
            "call_type": call.call_type,
            "duration_seconds": call.duration_seconds or 0,
            "started_at": call.started_at.isoformat() if call.started_at else None,
        })
    counts = {g: sum(1 for i in items if i["outcome"] in outs) for g, outs in HOT_GROUPS.items()}
    return {"items": items, "counts": counts, "days": days}



@router.get("/stripe-payments")
async def stripe_payments(_: AdminDep, db: DbDep, days: int = Query(60, ge=1, le=365)):
    """Every Stripe charge in the period, including payment-link and dashboard payments BlackSync never saw,
    with the BlackSync account it belongs to (by Stripe customer, else by the payer's email)."""
    from app.models.account import Membership, User
    from app.models.billing import BillingCustomer
    from app.services.billing import stripe_api

    if not stripe_api.ready():
        raise HTTPException(status_code=409, detail="Stripe isn't connected.")
    try:
        charges = await stripe_api.recent_charges(days)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stripe didn't answer: {str(exc)[:120]}") from exc
    by_customer = dict((await db.execute(select(BillingCustomer.stripe_customer_id, BillingCustomer.org_id))).all())
    emails = {(c["email"] or "").lower() for c in charges if c["email"]}
    by_email = {}
    if emails:
        rows = (await db.execute(select(func.lower(User.email), Membership.org_id)
                                 .join(Membership, Membership.user_id == User.id)
                                 .where(func.lower(User.email).in_(emails)))).all()
        by_email = {e: o for e, o in rows}
    org_ids = {*by_customer.values(), *by_email.values()}
    names = dict((await db.execute(select(Organization.id, Organization.name).where(Organization.id.in_(org_ids))))
                 .all()) if org_ids else {}
    items = []
    for c in charges:
        org = by_customer.get(c["customer"]) or by_email.get((c["email"] or "").lower())
        items.append({**c, "created": datetime.fromtimestamp(c["created"], tz=timezone.utc).isoformat(),
                      "account": {"id": str(org), "name": names.get(org, "")} if org else None})
    paid = [i for i in items if i["status"] == "succeeded"]
    return {"days": days, "items": items,
            "total_cents": sum((i["amount_cents"] or 0) - (i["refunded_cents"] or 0) for i in paid)}
