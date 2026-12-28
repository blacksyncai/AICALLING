"""
Phone numbers per account.

Customers see their numbers, pick the default caller ID, and either buy a number
(when self-serve is on) or request one. BlackSync admins search, buy, import and
release numbers for any account.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import structlog
from fastapi.responses import JSONResponse
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import settings
from app.models.account import Organization
from app.models.billing import BillingAudit, PhoneNumber, PhoneNumberRequest
from app.services import telephony
from app.services.auth import AdminDep, CtxDep, DbDep, ManagerDep
from app.services.billing import settings_store

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/phone-numbers", tags=["phone numbers"])
admin_router = APIRouter(prefix="/api/admin", tags=["admin"])


class NumberPatch(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    is_default: bool | None = None
    # Release it the day before each monthly renewal and swap in a new number in the same area code.
    auto_refresh: bool | None = None


class NumberRequestIn(BaseModel):
    area_code: str = Field(default="", max_length=8)
    note: str = Field(default="", max_length=500)


class PurchaseIn(BaseModel):
    carrier: Literal["signalwire", "twilio", "plivo"] | None = None
    number: str
    label: str = Field(default="", max_length=100)
    # The customer saw and accepted the $3.50/mo charge for a number beyond the plan's included ones.
    confirm_charge: bool = False


class AdminAssign(BaseModel):
    carrier: Literal["signalwire", "twilio", "plivo"] | None = None
    number: str
    mode: str = Field(pattern="^(purchase|import|plivo)$")
    label: str = Field(default="", max_length=100)
    request_id: uuid.UUID | None = None


class TelephonySettings(BaseModel):
    self_serve_numbers: bool | None = None


def _request_to_dict(r: PhoneNumberRequest) -> dict:
    return {"id": str(r.id), "area_code": r.area_code, "note": r.note, "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else None}


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=502, detail=str(exc))


async def _sync_billing(db, org_id: uuid.UUID) -> None:
    """Keep the additional-number add-on in step (never blocks the number change itself)."""
    from app.services.billing.subscriptions import sync_phone_quantity

    try:
        await sync_phone_quantity(db, org_id)
    except Exception as exc:
        log.error("phone_quantity_sync_failed", org_id=str(org_id), error=str(exc))


async def _own_number(db, org_id: uuid.UUID, number_id: uuid.UUID) -> PhoneNumber:
    row = await db.get(PhoneNumber, number_id)
    if not row or row.org_id != org_id or row.status != "active":
        raise HTTPException(status_code=404, detail="Number not found")
    return row


# ── Customer ──────────────────────────────────────────────────────────────────


@router.get("")
async def my_numbers(ctx: CtxDep, db: DbDep):
    numbers = await telephony.active_numbers(db, ctx.org.id)
    requests = (await db.execute(
        select(PhoneNumberRequest).where(PhoneNumberRequest.org_id == ctx.org.id)
        .order_by(PhoneNumberRequest.created_at.desc()).limit(20)
    )).scalars().all()
    from app.services.billing.subscriptions import phone_summary

    from app.services.number_registration import summaries
    registration_status = await summaries(db, numbers)
    cfg = await settings_store.get_all(db)
    pricing = await phone_summary(db, ctx.org.id)
    from app.services import phone_pack
    pricing["pack_credits"] = (await phone_pack.credits(db, ctx.org.id))["open"]
    from app.services import entitlements

    pricing["included_on_plan"] = await entitlements.included_numbers(db, ctx.org)
    from app.services.external_numbers import active
    from app.services.voice_connection import own_numbers
    health = await _health(db, ctx.org.id, numbers)
    return {
        "external": [{"id": r.id, "number": r.number, "label": r.label or "LC Phone", "status": "active"}
                     for r in await active(db, ctx.org.id)]
                    + [{"id": "own:" + n.number, "number": n.number, "label": "Your carrier", "status": "active"}
                       for n in await own_numbers(db, ctx.org.id)
                       if n.number not in {p.number for p in numbers}],
        "pricing": pricing,
        "numbers": [{**telephony.number_to_dict(n), "registration": registration_status.get(n.id),
                     "health": health.get(n.number)} for n in numbers],
        "requests": [_request_to_dict(r) for r in requests],
        # Fresh Number Pack credits always let the customer pick their own numbers.
        "self_serve": (bool(cfg["self_serve_numbers"]) or pricing["pack_credits"] > 0) and bool(telephony.purchase_carriers()),
        "purchase_carriers": telephony.purchase_carriers(),
        "recordings_enabled": settings.recordings_ready,
        # Numbers the carrier removed (e.g. deleted in Plivo) in the last 14 days, so the page can say so.
        "deactivated": [{"number": n.number, "released_at": n.released_at.isoformat() if n.released_at else None}
                        for n in (await db.execute(select(PhoneNumber).where(
                            PhoneNumber.org_id == ctx.org.id, PhoneNumber.status == "released",
                            PhoneNumber.provider_missing_since.is_not(None),
                            PhoneNumber.released_at >= datetime.now(timezone.utc) - timedelta(days=14))
                            .order_by(PhoneNumber.released_at.desc()).limit(20))).scalars()],
    }


async def _health(db, org_id: uuid.UUID, numbers) -> dict[str, dict]:
    """Last 7 days per number: dials, pickup rate, talk time; whether it's resting from campaign rotation."""
    from datetime import datetime, timezone
    from app.services import number_health

    per = await number_health.stats(db, org_id, [n.number for n in numbers])
    low = number_health.low_pickup(per)
    now = datetime.now(timezone.utc)
    out = {}
    for n in numbers:
        rest = n.rest_until.replace(tzinfo=timezone.utc) if n.rest_until and n.rest_until.tzinfo is None else n.rest_until
        out[n.number] = {**(per.get(n.number) or {"dials_7d": 0, "pickups_7d": 0, "dials_24h": 0,
                                                   "pickup_rate": None, "avg_talk_seconds": 0}),
                         "low_pickups": n.number in low,
                         "resting_until": rest.isoformat() if rest and rest > now else None,
                         "rest_reason": (n.rest_reason or "") if rest and rest > now else ""}
    return out


@router.post("/{number_id}/resume")
async def resume_number(number_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    """Put a rested number back into campaign rotation (e.g. after its spam label was disputed)."""
    row = await _own_number(db, ctx.org.id, number_id)
    row.rest_until, row.rest_reason = None, None
    await db.commit()
    return telephony.number_to_dict(row)


@router.patch("/{number_id}")
async def update_number(number_id: uuid.UUID, body: NumberPatch, ctx: ManagerDep, db: DbDep):
    row = await _own_number(db, ctx.org.id, number_id)
    if body.label is not None:
        row.label = body.label.strip()
    if body.is_default:
        await telephony.set_default(db, row)
    if body.auto_refresh is not None:
        from app.services import phone_pack

        try:
            await phone_pack.set_auto_refresh(db, row, body.auto_refresh)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    await db.commit()
    return telephony.number_to_dict(row)


@router.post("/requests", status_code=201)
async def request_number(body: NumberRequestIn, ctx: ManagerDep, db: DbDep):
    area = body.area_code.strip()
    if area and (not area.isdigit() or len(area) != 3):
        raise HTTPException(status_code=400, detail="Area code must be 3 digits.")
    open_count = (await db.execute(select(func.count()).select_from(PhoneNumberRequest).where(
        PhoneNumberRequest.org_id == ctx.org.id, PhoneNumberRequest.status == "open"))).scalar_one()
    if open_count >= 3:
        raise HTTPException(status_code=400, detail="You already have open requests — we'll get to them shortly.")
    req = PhoneNumberRequest(org_id=ctx.org.id, area_code=area, note=body.note.strip(), created_by=ctx.user.id)
    db.add(req)
    await db.commit()
    log.info("phone_number_requested", org_id=str(ctx.org.id), area_code=area)
    return _request_to_dict(req)


async def _require_self_serve(db, org_id=None) -> None:
    from app.services import phone_pack

    allowed = await settings_store.get(db, "self_serve_numbers") or (
        org_id is not None and (await phone_pack.credits(db, org_id))["open"] > 0)
    if not telephony.purchase_carriers() or not allowed:
        raise HTTPException(status_code=403, detail="Request a number and we'll set it up for you.")


@router.get("/available")
async def available_numbers(ctx: ManagerDep, db: DbDep, area_code: str = "", carrier: Literal["signalwire", "twilio", "plivo"] | None = None):
    await _require_self_serve(db, ctx.org.id)
    try:
        return {"numbers": await telephony.search_available(area_code.strip(), carrier=carrier)}
    except (telephony.TelephonyError, ValueError) as exc:
        raise _err(exc)


@router.post("/purchase", status_code=201)
async def purchase_number(body: PurchaseIn, ctx: ManagerDep, db: DbDep):
    await _require_self_serve(db, ctx.org.id)
    from app.services.billing.subscriptions import phone_summary

    try:
        carrier = telephony.purchase_carrier(body.carrier)
    except telephony.TelephonyError as exc:
        raise _err(exc)

    # No plan: buy the number on its own ($3.50/mo) through Stripe Checkout; it's bought once paid.
    if not (await phone_summary(db, ctx.org.id))["subscribed"]:
        from app.services.billing import purchases

        try:
            url = await purchases.checkout_phone_number(db, ctx.org, ctx.user.id, telephony.normalize(body.number), carrier=carrier)
        except purchases.BillingError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return JSONResponse(status_code=200, content={"checkout_url": url})
    from app.services.billing import purchases
    from app.services.billing.subscriptions import charge_for_new_number

    from app.services import phone_pack

    summary = await phone_summary(db, ctx.org.id)
    extra = summary["active"] >= summary["included"]
    if extra and (await phone_pack.credits(db, ctx.org.id))["open"] > 0:
        # A Fresh Number Pack credit covers it: no extra charge, and it's swapped for a fresh number monthly.
        try:
            row = await telephony.purchase(db, ctx.org.id, body.number, body.label or phone_pack.LABEL, carrier=carrier)
        except (telephony.TelephonyError, ValueError) as exc:
            raise _err(exc)
        phone_pack.mark(row)
        await db.commit()
        return {**telephony.number_to_dict(row), "used_pack_credit": True}
    if extra and not body.confirm_charge:
        raise HTTPException(status_code=409, detail={
            "code": "confirm_charge", "unit_cents": summary["unit_cents"], "included": summary["included"],
            "message": f"Your plan includes {summary['included']} number{'s' if summary['included'] != 1 else ''}. "
                       f"This one is ${summary['unit_cents'] / 100:.2f}/month, charged now (prorated) and on each renewal."})
    try:
        charged = await charge_for_new_number(db, ctx.org.id) if extra else False
    except purchases.BillingError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    try:
        row = await telephony.purchase(db, ctx.org.id, body.number, body.label, carrier=carrier)
    except (telephony.TelephonyError, ValueError) as exc:
        if charged:
            await _sync_billing(db, ctx.org.id)  # the number wasn't bought — take the add-on back down
        raise _err(exc)
    await _sync_billing(db, ctx.org.id)
    return telephony.number_to_dict(row)


# ── Admin ─────────────────────────────────────────────────────────────────────


@admin_router.get("/telephony")
async def telephony_status(_: AdminDep, db: DbDep):
    """Twilio + recording setup, and every number in the Twilio account with who has it."""
    out: dict = {
        "twilio_ready": settings.twilio_ready, "purchase_carriers": telephony.purchase_carriers(),
        "recordings_ready": settings.recordings_ready,
        "trunk_sid": "", "trunk_error": "", "owned": [], "owned_error": "", "owned_warnings": [],
        "settings": {k: v for k, v in (await settings_store.get_all(db)).items()
                     if k == "self_serve_numbers"},
        "open_requests": [],
    }
    reqs = (await db.execute(
        select(PhoneNumberRequest, Organization.name).join(Organization, Organization.id == PhoneNumberRequest.org_id)
        .where(PhoneNumberRequest.status == "open").order_by(PhoneNumberRequest.created_at)
    )).all()
    out["open_requests"] = [{**_request_to_dict(r), "org_id": str(r.org_id), "org_name": name} for r, name in reqs]
    try:
        if settings.twilio_ready:
            out["trunk_sid"] = await telephony.trunk_sid()
    except Exception as exc:
        out["trunk_error"] = str(exc)
    try:
        owned = await telephony.list_owned(warnings=out["owned_warnings"])
        assigned = {n.number: (n, name) for n, name in (await db.execute(
            select(PhoneNumber, Organization.name).join(Organization, Organization.id == PhoneNumber.org_id)
            .where(PhoneNumber.status == "active"))).all()}
        out["owned"] = [{
            **o, "on_trunk": o.get("carrier") in ("bandwidth", "signalwire", "plivo") or (bool(out["trunk_sid"]) and o["trunk_sid"] == out["trunk_sid"]),
            "org_id": str(assigned[o["number"]][0].org_id) if o["number"] in assigned else None,
            "org_name": assigned[o["number"]][1] if o["number"] in assigned else None,
        } for o in owned]
    except Exception as exc:
        out["owned_error"] = str(exc)
    return out


@admin_router.patch("/telephony/settings")
async def update_telephony_settings(body: TelephonySettings, admin: AdminDep, db: DbDep):
    for key, value in body.model_dump(exclude_none=True).items():
        await settings_store.set_value(db, key, value, admin.id, reason="Phone number settings")
    await db.commit()
    return {k: v for k, v in (await settings_store.get_all(db)).items() if k == "self_serve_numbers"}


@admin_router.get("/phone-numbers/available")
async def admin_available(_: AdminDep, area_code: str = "", contains: str = "", carrier: Literal["signalwire", "twilio", "plivo"] | None = None):
    try:
        return {"numbers": await telephony.search_available(area_code.strip(), contains.strip(), carrier=carrier)}
    except (telephony.TelephonyError, ValueError) as exc:
        raise _err(exc)


@admin_router.get("/orgs/{org_id}/phone-numbers")
async def admin_org_numbers(org_id: uuid.UUID, _: AdminDep, db: DbDep):
    if not await db.get(Organization, org_id):
        raise HTTPException(status_code=404, detail="Account not found")
    numbers = await telephony.active_numbers(db, org_id)
    reqs = (await db.execute(select(PhoneNumberRequest).where(
        PhoneNumberRequest.org_id == org_id, PhoneNumberRequest.status == "open"))).scalars().all()
    return {"numbers": [telephony.number_to_dict(n) for n in numbers],
            "requests": [_request_to_dict(r) for r in reqs], "twilio_ready": settings.twilio_ready,
            "purchase_carriers": telephony.purchase_carriers()}


@admin_router.post("/orgs/{org_id}/phone-numbers", status_code=201)
async def admin_assign(org_id: uuid.UUID, body: AdminAssign, admin: AdminDep, db: DbDep):
    if not await db.get(Organization, org_id):
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        if body.mode == "purchase":
            row = await telephony.purchase(db, org_id, body.number, body.label, carrier=body.carrier)
        elif body.mode == "plivo":
            row = await telephony.add_plivo_number(db, org_id, body.number, body.label)
        else:
            row = await telephony.import_owned(db, org_id, body.number, body.label)
    except (telephony.TelephonyError, ValueError) as exc:
        raise _err(exc)
    if body.request_id:
        req = await db.get(PhoneNumberRequest, body.request_id)
        if req and req.org_id == org_id and req.status == "open":
            req.status = "fulfilled"
    db.add(BillingAudit(admin_id=admin.id, org_id=org_id, target="phone_numbers", previous="",
                        adjustment=body.mode, new=row.number, reason=f"Number {body.mode}d by admin"))
    await db.commit()
    await _sync_billing(db, org_id)
    return telephony.number_to_dict(row)


class MoveNumberIn(BaseModel):
    org_id: uuid.UUID


@admin_router.post("/phone-numbers/{number_id}/move")
async def admin_move_number(number_id: uuid.UUID, body: MoveNumberIn, admin: AdminDep, db: DbDep):
    """Move a number that was put on the wrong account to the right one. Audited."""
    from app.models.account import Organization
    from app.models.billing import BillingAudit

    row = await db.get(PhoneNumber, number_id)
    if not row or row.status != "active":
        raise HTTPException(status_code=404, detail="Number not found")
    target = await db.get(Organization, body.org_id)
    if not target:
        raise HTTPException(status_code=404, detail="Account not found")
    source = await db.get(Organization, row.org_id) if row.org_id else None
    try:
        await telephony.move_number(db, row, target.id)
    except telephony.TelephonyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    db.add(BillingAudit(admin_id=admin.id, org_id=target.id, target="phone_number",
                        previous=(source.name if source else "none")[:64], adjustment="moved", new=target.name[:64],
                        reason=f"{row.number} moved from {source.name if source else 'no account'} to {target.name}"))
    await db.commit()
    for org_id in filter(None, {source.id if source else None, target.id}):
        await _sync_billing(db, org_id)  # extra-number charges follow the number
    return {**telephony.number_to_dict(row), "from_account": source.name if source else None, "to_account": target.name}


@admin_router.delete("/phone-numbers/{number_id}")
async def admin_release(number_id: uuid.UUID, admin: AdminDep, db: DbDep, return_to_twilio: bool = False):
    row = await db.get(PhoneNumber, number_id)
    if not row or row.status != "active":
        raise HTTPException(status_code=404, detail="Number not found")
    org_id, number = row.org_id, row.number
    try:
        await telephony.release(db, row, return_to_twilio=return_to_twilio)
    except telephony.TelephonyError as exc:
        raise _err(exc)
    db.add(BillingAudit(admin_id=admin.id, org_id=org_id, target="phone_numbers", previous=number,
                        adjustment="released" if return_to_twilio else "unassigned", new="",
                        reason="Released to carrier" if return_to_twilio else "Unassigned by admin"))
    await db.commit()
    await _sync_billing(db, org_id)
    return {"ok": True}


@admin_router.post("/phone-number-requests/{request_id}/decline")
async def admin_decline(request_id: uuid.UUID, _: AdminDep, db: DbDep):
    req = await db.get(PhoneNumberRequest, request_id)
    if not req or req.status != "open":
        raise HTTPException(status_code=404, detail="Request not found")
    req.status = "declined"
    await db.commit()
    return _request_to_dict(req)


# ── Texting (the account's own SMS provider) ─────────────────────────────────


class MessagingIn(BaseModel):
    provider: str = Field(pattern="^(twilio|telnyx)$")
    account_sid: str = Field(default="", max_length=64)
    secret: str = Field(default="", max_length=256)  # empty = keep the saved one (same provider)
    from_number: str = Field(max_length=32)
    messaging_profile_id: str = Field(default="", max_length=64)


class MessagingTestIn(BaseModel):
    to: str = Field(max_length=32)


def _messaging_to_dict(conn) -> dict:
    if conn is None:
        return {"connected": False}
    sid = conn.account_sid or ""
    return {
        "connected": True,
        "provider": conn.provider,
        "account_sid": f"{sid[:6]}…{sid[-4:]}" if sid else "",
        "from_number": conn.from_number,
        "messaging_profile_id": conn.messaging_profile_id,
        "account_label": conn.account_label,
        "last_error": conn.last_error,
        "verified_at": conn.verified_at.isoformat() if conn.verified_at else None,
        "last_sent_at": conn.last_sent_at.isoformat() if conn.last_sent_at else None,
    }


async def _messaging(db, org_id):
    from app.models.messaging import MessagingConnection

    return (await db.execute(select(MessagingConnection).where(MessagingConnection.org_id == org_id))).scalar_one_or_none()


@router.get("/messaging")
async def get_messaging(ctx: CtxDep, db: DbDep):
    return _messaging_to_dict(await _messaging(db, ctx.org.id))


@router.put("/messaging")
async def save_messaging(body: MessagingIn, ctx: ManagerDep, db: DbDep):
    """Connect (or update) the account's own texting provider. Credentials are checked before saving."""
    from datetime import datetime, timezone

    from app.models.messaging import MessagingConnection
    from app.services import secret_store, sms
    from app.services.contacts import normalize_phone

    if not secret_store.available():
        raise HTTPException(status_code=503, detail="We couldn't save this connection right now — please try again in a moment.")
    existing = await _messaging(db, ctx.org.id)
    secret = body.secret.strip()
    if not secret and existing and existing.provider == body.provider:
        secret = secret_store.decrypt_value(existing.secret_enc)
    if not secret:
        raise HTTPException(status_code=400, detail="Enter the Auth Token." if body.provider == "twilio" else "Enter the API key.")
    from_number = normalize_phone(body.from_number)
    if len(from_number) < 11:
        raise HTTPException(status_code=400, detail="Enter the number to text from, e.g. +14155550123.")
    sid = body.account_sid.strip() if body.provider == "twilio" else ""
    if body.provider == "twilio" and not sid and existing and existing.provider == "twilio":
        sid = existing.account_sid
    try:
        label = await sms.verify(body.provider, sid, secret, from_number)
    except sms.SmsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # network trouble reaching the provider
        log.warning("messaging_verify_failed", provider=body.provider, error=str(exc)[:200])
        raise HTTPException(status_code=502, detail="We couldn't reach your texting provider — try again in a moment.")
    conn = existing or MessagingConnection(org_id=ctx.org.id, provider=body.provider)
    conn.provider = body.provider
    conn.account_sid = sid
    conn.secret_enc = secret_store.encrypt_value(secret)
    conn.from_number = from_number
    conn.messaging_profile_id = body.messaging_profile_id.strip() if body.provider == "telnyx" else ""
    conn.account_label = label[:255]
    conn.last_error = None
    conn.verified_at = datetime.now(timezone.utc)
    if existing is None:
        db.add(conn)
    await db.commit()
    log.info("messaging_connected", org_id=str(ctx.org.id), provider=body.provider)
    return _messaging_to_dict(conn)


@router.delete("/messaging")
async def delete_messaging(ctx: ManagerDep, db: DbDep):
    conn = await _messaging(db, ctx.org.id)
    if conn:
        await db.delete(conn)
        await db.commit()
    return {"connected": False}


@router.post("/messaging/test")
async def test_messaging(body: MessagingTestIn, ctx: ManagerDep, db: DbDep):
    """Send one test text to a number the manager types in (usually their own phone)."""
    from datetime import datetime, timezone

    from app.services import secret_store, sms
    from app.services.contacts import normalize_phone

    conn = await _messaging(db, ctx.org.id)
    if conn is None:
        raise HTTPException(status_code=400, detail="Connect a texting account first.")
    to = normalize_phone(body.to)
    if len(to) < 11:
        raise HTTPException(status_code=400, detail="Enter the number to text, e.g. +14155550123.")
    try:
        await sms.send(conn.provider, conn.account_sid, secret_store.decrypt_value(conn.secret_enc), conn.from_number,
                       to, f"Test text from {ctx.org.name or 'BlackSync'}: texting is set up and working.",
                       conn.messaging_profile_id)
    except sms.SmsError as exc:
        conn.last_error = str(exc)
        await db.commit()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.warning("messaging_test_failed", error=str(exc)[:200])
        raise HTTPException(status_code=502, detail="We couldn't reach your texting provider — try again in a moment.")
    conn.last_error = None
    conn.last_sent_at = datetime.now(timezone.utc)
    await db.commit()
    return {"sent": True, "to": to}
