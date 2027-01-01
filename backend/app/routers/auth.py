"""
Auth router — sign in/out, the current session, switching organizations,
and accepting team invites.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.billing.credits import exact, exact_balance_milli
from app.config import settings
from app.database import get_db
from app.models.account import Invite, Membership, Organization, User
from app.services.reporting import DEFAULT_TIMEZONE
from app.services.auth import (
    admin_unlocked, check_password_strength, clear_session_cookie, get_current_user, hash_password, normalize_email,
    resolve_org, set_session_cookie, sha256, verify_password,
)

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginBody(BaseModel):
    email: str
    password: str


class SwitchOrgBody(BaseModel):
    org_id: uuid.UUID | None = None


class AcceptInviteBody(BaseModel):
    first_name: str = ""
    last_name: str = ""
    password: str = ""


def user_to_dict(u: User) -> dict:
    return {
        "id": str(u.id),
        "email": u.email,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "phone": u.phone,
        "is_superadmin": u.is_superadmin,
        "created_at": u.created_at.isoformat() if u.created_at else None,
    }


def org_to_dict(o: Organization) -> dict:
    return {
        "id": str(o.id),
        "name": o.name,
        "status": o.status,
        "credits_balance": exact(exact_balance_milli(o)),
        "unlimited_credits": o.unlimited_credits,
        "timezone": o.timezone or DEFAULT_TIMEZONE,
        "lead_finder_enabled": o.lead_finder_enabled is not False,
        "models_unlocked": o.models_unlocked is True,
        "fact_card_enabled": o.fact_card_enabled is True,
        "redact_sensitive": o.redact_sensitive is not False,
        "industry": o.industry,
        "onboarding": o.onboarding or None,
        "lead_credits": o.lead_credits_balance or 0,
        "lead_credits_unlimited": o.lead_credits_unlimited is True,
        "max_dials_per_contact": o.max_dials_per_contact,
        "created_at": o.created_at.isoformat() if o.created_at else None,
    }


async def session_payload(db: AsyncSession, user: User, request: Request | None = None) -> dict:
    from app.services.account_tree import effective_brand
    from app.services.auth import resolve_request_org
    from app.services.white_label import public_brand, request_brand

    org, role = await resolve_request_org(db, user, request) if request else await resolve_org(db, user)
    rows = (await db.execute(
        select(Membership, Organization).join(Organization, Organization.id == Membership.org_id)
        .where(Membership.user_id == user.id).order_by(Organization.name)
    )).all()
    bound = await request_brand(db, request) if request else None
    from app.routers.sparky import has_access as sparky_access

    return {
        "branding": await effective_brand(db, org.id) if org else public_brand(None),
        "user": user_to_dict(user),
        "org": org_to_dict(org) if org else None,
        "role": role,
        "impersonating": role == "superadmin",
        "memberships": [{"org_id": str(o.id), "org_name": o.name, "role": m.role} for m, o in rows
                        if not bound or o.id == bound.org_id],
        "auth_provider": "clerk" if settings.clerk_enabled else "password",
        "features": {"sparky": await sparky_access(db, org.id if org else None, user)},
    }


async def _find_invite(db: AsyncSession, token: str) -> Invite:
    invite = (await db.execute(select(Invite).where(Invite.token_hash == sha256(token)))).scalar_one_or_none()
    if not invite or invite.accepted_at:
        raise HTTPException(status_code=404, detail="This invite link is invalid or was already used.")
    expires = invite.expires_at if invite.expires_at.tzinfo else invite.expires_at.replace(tzinfo=timezone.utc)
    if expires < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="This invite has expired — ask for a new one.")
    return invite


# ── Routes ────────────────────────────────────────────────────────────────────


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response,
                db: Annotated[AsyncSession, Depends(get_db)]):
    if settings.clerk_enabled:
        raise HTTPException(status_code=400, detail="Use the sign-in page to sign in.")
    user = (await db.execute(select(User).where(User.email == normalize_email(body.email)))).scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Wrong email or password")
    user.last_login_at = datetime.now(timezone.utc)
    await db.commit()
    set_session_cookie(response, request, user)
    log.info("user_login", user_id=str(user.id))
    return await session_payload(db, user, request)


@router.post("/logout")
async def logout(response: Response):
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
async def me(request: Request, user: Annotated[User, Depends(get_current_user)], db: Annotated[AsyncSession, Depends(get_db)]):
    return await session_payload(db, user, request)


@router.post("/switch-org")
async def switch_org(body: SwitchOrgBody, request: Request, user: Annotated[User, Depends(get_current_user)],
                     db: Annotated[AsyncSession, Depends(get_db)]):
    """Work in another organization: one you belong to, or any org for super-admins.
    org_id=null returns a super-admin to their own account."""
    from app.services.white_label import request_brand
    bound = await request_brand(db, request)
    if bound and body.org_id not in (None, bound.org_id):
        raise HTTPException(403, "Switch workspaces from the platform's main domain.")
    if body.org_id is None:
        user.active_org_id = None
    else:
        member = (await db.execute(select(Membership).where(
            Membership.user_id == user.id, Membership.org_id == body.org_id))).scalar_one_or_none()
        if not member and not user.is_superadmin:
            raise HTTPException(status_code=403, detail="You're not a member of that account.")
        if not member and not admin_unlocked(request, user):
            # Viewing a customer's account is an admin-portal action: it needs the admin unlock too.
            raise HTTPException(status_code=403, detail="Unlock the admin portal first.")
        if not await db.get(Organization, body.org_id):
            raise HTTPException(status_code=404, detail="Account not found")
        user.active_org_id = body.org_id
    postgres = getattr(getattr(db.bind, "dialect", None), "name", "") == "postgresql"
    if postgres:
        # Saving the switch waits on any lock held on the account row. Fail fast with a clear message (and log what
        # held it) instead of hanging until the browser gives up.
        await db.execute(text("SET LOCAL lock_timeout = '5s'"))
    try:
        await db.commit()
    except DBAPIError as exc:
        if not postgres or "lock timeout" not in str(exc).lower():
            raise
        await db.rollback()
        await _log_long_transactions(body.org_id)
        raise HTTPException(status_code=503, detail="That account is busy for a moment. Try again in a few seconds.")
    return await session_payload(db, user, request)


async def _log_long_transactions(org_id) -> None:
    """What's holding locks: transactions open for more than 5 seconds (query text cut short, no values)."""
    from app.database import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as s:
            rows = (await s.execute(text(
                "SELECT pid, state, wait_event_type, extract(epoch FROM now() - xact_start)::int AS age, "
                "left(regexp_replace(query, '\\s+', ' ', 'g'), 300) AS query FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND xact_start < now() - interval '5 seconds' ORDER BY xact_start LIMIT 10"))).mappings().all()
        log.warning("switch_org_lock_timeout", org_id=str(org_id), holders=[dict(r) for r in rows])
    except Exception as exc:  # diagnostics only
        log.warning("switch_org_lock_timeout", org_id=str(org_id), error=str(exc)[:200])


@router.get("/invites/{token}")
async def get_invite(token: str, db: Annotated[AsyncSession, Depends(get_db)]):
    invite = await _find_invite(db, token)
    org = await db.get(Organization, invite.org_id)
    existing = (await db.execute(select(User.id).where(User.email == invite.email))).scalar_one_or_none()
    return {"email": invite.email, "org_name": org.name if org else "", "role": invite.role,
            "existing_user": existing is not None}


@router.post("/invites/{token}/accept")
async def accept_invite(token: str, body: AcceptInviteBody, request: Request, response: Response,
                        db: Annotated[AsyncSession, Depends(get_db)]):
    """New users set their name and password; existing users confirm with their password."""
    invite = await _find_invite(db, token)
    user = (await db.execute(select(User).where(User.email == invite.email))).scalar_one_or_none()
    if user:
        if not verify_password(body.password, user.password_hash):
            raise HTTPException(status_code=401, detail="Enter your existing BlackSync password to join.")
    else:
        check_password_strength(body.password)
        if not body.first_name.strip():
            raise HTTPException(status_code=400, detail="Enter your first name.")
        user = User(
            id=uuid.uuid4(), email=invite.email, first_name=body.first_name.strip(),
            last_name=body.last_name.strip(), password_hash=hash_password(body.password),
        )
        db.add(user)
        await db.flush()
    already = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.org_id == invite.org_id))).scalar_one_or_none()
    if not already:
        db.add(Membership(user_id=user.id, org_id=invite.org_id, role=invite.role))
    user.active_org_id = invite.org_id
    user.last_login_at = datetime.now(timezone.utc)
    invite.accepted_at = datetime.now(timezone.utc)
    await db.commit()
    set_session_cookie(response, request, user)
    log.info("invite_accepted", user_id=str(user.id), org_id=str(invite.org_id))
    return await session_payload(db, user, request)


@router.post("/invites/{token}/join")
async def join_invite(token: str, request: Request, user: Annotated[User, Depends(get_current_user)],
                      db: Annotated[AsyncSession, Depends(get_db)]):
    """Signed-in users (e.g. via Clerk) join the invite's account with their current login."""
    used = (await db.execute(select(Invite).where(Invite.token_hash == sha256(token)))).scalar_one_or_none()
    if used is not None and used.accepted_at:
        # Creating the login already accepted the invite (first sign-in joins pending invites), so the Join button
        # on the still-open page used to say "invalid or already used". If they're in the account, just open it.
        member = (await db.execute(select(Membership).where(
            Membership.user_id == user.id, Membership.org_id == used.org_id))).scalar_one_or_none()
        if member is not None:
            user.active_org_id = used.org_id
            await db.commit()
            return await session_payload(db, user, request)
    invite = await _find_invite(db, token)
    already = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.org_id == invite.org_id))).scalar_one_or_none()
    if not already:
        db.add(Membership(user_id=user.id, org_id=invite.org_id, role=invite.role))
    user.active_org_id = invite.org_id
    invite.accepted_at = datetime.now(timezone.utc)
    await db.commit()
    log.info("invite_joined", user_id=str(user.id), org_id=str(invite.org_id))
    return await session_payload(db, user, request)


# ── Clerk's emails, sent from our own address ───────────────────────────────────


@router.post("/clerk/email-webhook", include_in_schema=False)
async def clerk_email_webhook(request: Request):
    """Clerk `email.created` webhook: send the email from EMAIL_FROM (see services/clerk_emails.py)."""
    from app.services import clerk_emails
    from app.services.email import send_email

    body = await request.body()
    try:
        clerk_emails.verify({k.lower(): v for k, v in request.headers.items()}, body)
    except clerk_emails.BadSignature as exc:
        log.warning("clerk_email_webhook_rejected", reason=str(exc))
        raise HTTPException(status_code=401, detail="Invalid signature")
    import json

    msg = clerk_emails.to_send(json.loads(body or b"{}"))
    if msg is None:
        return {"sent": False}
    ok = await send_email(*msg, kind="auth")
    log.info("clerk_email_relayed", sent=ok, slug=(json.loads(body).get("data") or {}).get("slug"))
    if not ok:
        raise HTTPException(status_code=502, detail="Email provider error")  # Clerk/Svix retries
    return {"sent": True}
