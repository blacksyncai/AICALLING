"""
Billing & Usage — plans, calling credits, auto-recharge, the lead-lookup
balance, invoices and payment methods, plus the verified Stripe webhook and
the BlackSync admin billing controls.

Money-moving actions need an account owner/admin. Prices always come from the
server-side catalog verified against Stripe; the browser never sends amounts
that are trusted, and the organization always comes from the session.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import settings
from app.models.account import CreditTransaction, Organization
from app.models.agent import Agent
from app.models.billing import (
    AutoRecharge, BillingAudit, BillingSubscription, CallUsage, EntitlementOverride, LookupBalanceTransaction, Purchase,
)
from app.services import entitlements
from app.services.auth import AdminDep, CtxDep, DbDep, ManagerDep
from app.services.billing import (
    catalog, credits, helcim_api, lookups, purchases, recharge, settings_store, stripe_api, subscriptions, wallet, webhooks,
)
from app.services.billing.purchases import BillingError

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/billing", tags=["billing"])
admin_router = APIRouter(prefix="/api/admin", tags=["admin"])


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).isoformat()


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, BillingError):
        return HTTPException(status_code=exc.status, detail=str(exc))
    if isinstance(exc, stripe_api.StripeNotConfigured):
        return HTTPException(status_code=409, detail="Payments aren't set up yet.")
    log.error("billing_provider_error", error=str(exc), error_type=exc.__class__.__name__)
    return HTTPException(status_code=502, detail="The payment provider had a problem. Please try again.")


async def _guard(coro):
    try:
        return await coro
    except HTTPException:
        raise
    except Exception as exc:
        raise _err(exc)


# ── Shared payloads ───────────────────────────────────────────────────────────


async def _plan_payload(db, org_id: uuid.UUID) -> dict:
    row = await db.get(BillingSubscription, org_id)
    if row is None:
        return {"status": "none", "plan_key": None, "name": None}
    plan = catalog.PLANS.get(row.plan_key or "")
    return {
        "status": row.status, "plan_key": row.plan_key, "agent_slots": row.agent_slots or 0,
        "custom": row.custom_credits is not None, "legacy": bool(plan and plan.get("legacy")),
        # A price we don't manage (e.g. an older plan) is shown as-is and left alone.
        "name": plan["name"] if plan else "Custom plan", "managed": bool(plan),
        "amount_cents": plan["amount_cents"] if plan else None,
        "included_credits": (row.custom_credits if row.custom_credits is not None else plan["included_credits"]) if plan else None,
        "current_period_end": _iso(row.current_period_end), "cancel_at_period_end": row.cancel_at_period_end,
    }


def _tx(t: CreditTransaction) -> dict:
    # Exact amounts (thousandths of a credit) when recorded; whole credits on older rows.
    amount = t.amount_milli / 1000 if t.amount_milli is not None else t.amount
    after = t.balance_after_milli / 1000 if t.balance_after_milli is not None else t.balance_after
    return {"id": str(t.id), "amount": amount, "balance_after": after, "kind": t.kind, "note": t.note,
            "call_id": str(t.call_id) if t.call_id else None, "created_at": _iso(t.created_at)}


def _ltx(t: LookupBalanceTransaction, admin: bool = False) -> dict:
    out = {"id": str(t.id), "amount_cents": t.amount_cents, "balance_after_cents": t.balance_after_cents,
           "kind": t.kind, "note": t.note, "created_at": _iso(t.created_at),
           "contact_id": str(t.contact_id) if t.contact_id else None}
    if admin:  # what the data cost us: support, refunds and margin checks only
        out["provider_cost_cents"] = (round(t.provider_cost_micro / 10_000, 2) if t.provider_cost_micro is not None
                                      else None)
    return out


def _purchase(p: Purchase) -> dict:
    return {"id": str(p.id), "kind": p.kind, "pack_key": p.pack_key, "amount_cents": p.amount_cents,
            "credits": p.credits, "status": p.status, "error": p.error, "refunded_cents": p.refunded_cents,
            "created_at": _iso(p.created_at), "fulfilled_at": _iso(p.fulfilled_at)}


def _public_plan(key: str, available: bool) -> dict:
    plan = catalog.PLANS[key]
    out = {k: v for k, v in plan.items() if k not in ("price_env", "lookup_key")}
    if plan.get("quote_label"):
        out["amount_cents"] = None  # quoted per business — don't publish the floor
    return {**out,
            "limits": catalog.plan_limits(key), "self_serve": catalog.self_serve(key), "available": available}


async def _booking_links(db) -> dict:
    cfg = await settings_store.get_all(db)
    return {k: cfg.get(k) for k in ("sales_booking_url", "onboarding_booking_url", "expert_booking_url")}


async def _catalog_payload() -> dict:
    prices = await catalog.resolve_prices()

    def ok(key):
        return prices.get(key, {}).get("status") == "ok"

    return {
        "stripe_ready": stripe_api.ready(),
        "helcim_ready": helcim_api.ready(),
        "plans": [_public_plan(k, ok(k)) for k in catalog.PLAN_ORDER],
        "agent_addon": {**catalog.AGENT_ADDON, "available": ok(catalog.AGENT_ADDON["key"])},
        "packs": [{**catalog.CREDIT_PACKS[k], "available": ok(k),
                   "cents_per_credit": catalog.CREDIT_PACKS[k]["amount_cents"] / catalog.CREDIT_PACKS[k]["credits"]}
                  for k in catalog.PACK_ORDER],
        # Wallet top-ups ($10 / $20 / $50, or any amount in wallet_custom's range): inline prices, no catalog setup.
        "lookup_funds": [{"key": f"wallet_{c}", "name": f"${c // 100}", "amount_cents": c,
                          "available": stripe_api.ready() or helcim_api.ready()} for c in wallet.TOP_UPS_CENTS],
        "wallet_custom": {"min_cents": wallet.CUSTOM_MIN_CENTS, "max_cents": wallet.CUSTOM_MAX_CENTS},
        "phone_addon": {**catalog.PHONE_ADDON, "available": ok(catalog.PHONE_ADDON["key"])},
    }


# ── Customer: overview & catalog ──────────────────────────────────────────────


@router.get("/overview")
async def overview(ctx: CtxDep, db: DbDep):
    org = ctx.org
    breakdown = await credits.breakdown(db, org)
    since = datetime.now(timezone.utc) - timedelta(days=30)
    used_30d = (await db.execute(select(func.coalesce(func.sum(CallUsage.credits_deducted), 0)).where(
        CallUsage.org_id == org.id, CallUsage.created_at >= since))).scalar_one()
    seconds_30d = (await db.execute(select(func.coalesce(func.sum(CallUsage.connected_seconds), 0)).where(
        CallUsage.org_id == org.id, CallUsage.created_at >= since))).scalar_one()
    txs = (await db.execute(select(CreditTransaction).where(CreditTransaction.org_id == org.id)
                            .order_by(CreditTransaction.created_at.desc()).limit(8))).scalars().all()
    ltxs = (await db.execute(select(LookupBalanceTransaction).where(LookupBalanceTransaction.org_id == org.id)
                             .order_by(LookupBalanceTransaction.created_at.desc()).limit(8))).scalars().all()
    activity = sorted(
        [{"type": "credits", **_tx(t)} for t in txs] + [{"type": "lookup", **_ltx(t)} for t in ltxs],
        key=lambda a: a["created_at"] or "", reverse=True)[:10]
    ar = await db.get(AutoRecharge, org.id)
    return {
        "plan": await _plan_payload(db, org.id),
        "credits": {**breakdown, "used_30d": int(used_30d), "minutes_30d": round(int(seconds_30d) / 60, 1),
                    "estimated_value_cents": round(breakdown["balance"] * breakdown["cents_per_credit"])},
        "lookups": await lookups.status(db, org),
        "phones": await subscriptions.phone_summary(db, org.id),
        "auto_recharge": {"enabled": bool(ar and ar.enabled), "threshold": ar.threshold if ar else None,
                          "pack_key": ar.pack_key if ar else None, "last_error": ar.last_error if ar else None},
        "activity": activity,
        "stripe_ready": stripe_api.ready(),
        "can_manage": ctx.can_manage,
    }


@router.get("/catalog")
async def get_catalog(ctx: CtxDep, db: DbDep):
    return {**await _catalog_payload(), "current_plan": await _plan_payload(db, ctx.org.id),
            "pack_access": await purchases.pack_access(db, ctx.org), "links": await _booking_links(db)}


@router.get("/public/plans")
async def public_plans(db: DbDep):
    """The plan lineup for the public pricing page (no sign-in, no prices ids or Stripe details)."""
    return {"plans": [_public_plan(k, True) for k in catalog.PLAN_ORDER],
            "packs": [{k: v for k, v in catalog.CREDIT_PACKS[k].items() if k not in ("price_id", "lookup_key")}
                      for k in catalog.PACK_ORDER],
            "agent_addon": {k: v for k, v in catalog.AGENT_ADDON.items() if k != "lookup_key"},
            "phone_addon": {k: v for k, v in catalog.PHONE_ADDON.items() if k != "lookup_key"},
            "links": await _booking_links(db)}


@router.get("/entitlements")
async def my_entitlements(ctx: CtxDep, db: DbDep):
    from app.services import entitlements

    out = await entitlements.summary(db, ctx.org)
    # Admin notes on overrides are internal; the customer sees only the access they have.
    out.pop("overrides", None)
    if out.get("override"):
        out["override"] = {k: v for k, v in out["override"].items() if k in ("plan", "expires_at")}
    return {**out, "managed_onboarding": ctx.org.managed_onboarding, "links": await _booking_links(db)}


def _lowest_rate(rates: dict) -> float | None:
    """The cheapest per-minute AI rate among models customers can pick (what pricing leads with)."""
    from app.agent.models import model_catalog

    offered = [float(rates[m["id"]]) for m in model_catalog() if m.get("id") in rates]
    return min(offered) if offered else None


@router.get("/rates")
async def rates(ctx: CtxDep, db: DbDep):
    """Credit rate per model (for the agent editor) and what a credit is worth to this account."""
    cfg = await settings_store.get_all(db)
    return {"model_rates": cfg["model_credit_rates"], "premium_voice_surcharge": cfg["premium_voice_surcharge"],
            "phone_minute_fee": cfg["phone_minute_fee"], "free_test_minutes": cfg["free_test_minutes"],
            "min_ai_billable_seconds": cfg["min_ai_billable_seconds"],
            "lowest_credits_per_minute": _lowest_rate(cfg["model_credit_rates"]),
            "cents_per_credit": round(await credits.cents_per_credit(db, ctx.org.id), 4)}


@router.get("/agents/{agent_id}/rate")
async def agent_rate(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    agent = await db.get(Agent, agent_id)
    if not agent or agent.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Agent not found")
    rate = await credits.rate_for_agent(db, agent)
    cpc = await credits.cents_per_credit(db, ctx.org.id)
    return {"credits_per_minute": rate, "approx_cents_per_minute": round(rate * cpc, 2),
            "premium_voice": await credits._is_premium(agent)}


# ── Plans ─────────────────────────────────────────────────────────────────────


class PlanChange(BaseModel):
    confirm: bool = False


class PlanCheckoutIn(BaseModel):
    # The user ticked "I agree to the Terms of Service and authorize recurring subscription charges…".
    accept_terms: bool = False
    terms_version: str = Field(default="", max_length=32)


@router.post("/plans/{plan_key}/checkout")
async def plan_checkout(plan_key: str, request: Request, ctx: ManagerDep, db: DbDep, body: PlanCheckoutIn | None = None):
    """Start a first subscription. The Terms of Service must be accepted here, on the server, before any
    checkout session exists; the acceptance is recorded with the plan and billing interval."""
    from app.services.billing import terms

    body = body or PlanCheckoutIn()
    if not body.accept_terms:
        raise HTTPException(status_code=400, detail={
            "code": "terms_required", "message": "Please agree to the Terms of Service to continue."})
    if body.terms_version != terms.TERMS_VERSION:
        raise HTTPException(status_code=409, detail={
            "code": "terms_updated", "message": "Our Terms of Service were just updated. Reload the page and review them."})
    plan = catalog.PLANS.get(plan_key)
    sub = await db.get(BillingSubscription, ctx.org.id)
    if not plan or plan_key == "managed" or not catalog.self_serve(plan_key) or (
            sub and sub.status in ("active", "trialing", "past_due", "incomplete")):
        # Not a plan this account can start: the usual refusal, and no acceptance is recorded.
        return await _guard(purchases.checkout_plan(db, ctx.org, ctx.user.id, plan_key))
    accepted = await terms.record(db, org_id=ctx.org.id, user_id=ctx.user.id, plan_key=plan_key,
                                  interval=plan.get("interval") or "month", amount_cents=plan.get("amount_cents"),
                                  ip=request.client.host if request.client else "",
                                  user_agent=request.headers.get("user-agent", ""))
    await db.commit()
    log.info("terms_accepted", org_id=str(ctx.org.id), user_id=str(ctx.user.id), version=terms.TERMS_VERSION,
             plan=plan_key, acceptance_id=str(accepted.id))
    url = await _guard(purchases.checkout_plan(db, ctx.org, ctx.user.id, plan_key,
                                               terms_acceptance=(str(accepted.id), terms.TERMS_VERSION)))
    return url if isinstance(url, dict) else {"url": url}


@router.get("/terms")
async def terms_status(ctx: CtxDep, db: DbDep):
    """The current terms version, and whether this account has to agree again after a material change."""
    from app.models.billing import BillingSubscription
    from app.services.billing import terms

    sub = await db.get(BillingSubscription, ctx.org.id)
    live = bool(sub and sub.status in ("active", "trialing", "past_due"))
    last = await terms.latest(db, ctx.org.id)
    return {"version": terms.TERMS_VERSION, "url": terms.TERMS_URL,
            "accepted_version": last.terms_version if last else None,
            "accepted_at": last.accepted_at.isoformat() if last and last.accepted_at else None,
            "renewal_needed": await terms.needs_renewal(db, ctx.org.id, live)}


class TermsRenewIn(BaseModel):
    terms_version: str = Field(max_length=32)


@router.post("/terms/accept")
async def accept_updated_terms(body: TermsRenewIn, request: Request, ctx: ManagerDep, db: DbDep):
    """A current subscriber agreeing to updated terms (only asked after a material change)."""
    from app.models.billing import BillingSubscription
    from app.services.billing import terms

    if body.terms_version != terms.TERMS_VERSION:
        raise HTTPException(status_code=409, detail="Our Terms of Service were just updated. Reload the page.")
    sub = await db.get(BillingSubscription, ctx.org.id)
    plan = catalog.PLANS.get(sub.plan_key or "", {}) if sub else {}
    await terms.record(db, org_id=ctx.org.id, user_id=ctx.user.id, plan_key=(sub.plan_key if sub else "") or "",
                       interval=plan.get("interval") or "", amount_cents=plan.get("amount_cents"), context="renewal",
                       ip=request.client.host if request.client else "", user_agent=request.headers.get("user-agent", ""))
    await db.commit()
    return {"ok": True, "version": terms.TERMS_VERSION}


@router.post("/plans/{plan_key}/preview")
async def plan_preview(plan_key: str, ctx: ManagerDep, db: DbDep):
    return await _guard(subscriptions.preview_change(db, ctx.org.id, plan_key))


@router.post("/plans/{plan_key}/change")
async def plan_change(plan_key: str, body: PlanChange, ctx: ManagerDep, db: DbDep):
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Please confirm the plan change.")
    await _guard(subscriptions.change_plan(db, ctx.org.id, plan_key, ctx.user.id))
    return await _plan_payload(db, ctx.org.id)


class SlotsIn(BaseModel):
    quantity: int = Field(ge=0, le=50)
    confirm: bool = False


@router.post("/addons/agents/preview")
async def agent_slots_preview(body: SlotsIn, ctx: ManagerDep, db: DbDep):
    return await _guard(subscriptions.preview_agent_slots(db, ctx.org.id, body.quantity))


@router.post("/addons/agents")
async def agent_slots_set(body: SlotsIn, ctx: ManagerDep, db: DbDep):
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Please confirm the change to your agent slots.")
    await _guard(subscriptions.set_agent_slots(db, ctx.org.id, body.quantity, ctx.user.id))
    return await _plan_payload(db, ctx.org.id)


class PhonePacksIn(BaseModel):
    quantity: int = Field(ge=0, le=10)
    area_code: str = Field(default="", max_length=3, pattern=r"^\d{0,3}$")
    confirm: bool = False


async def _packs_payload(db, org_id) -> dict:
    from app.services import phone_pack, telephony

    row = await db.get(BillingSubscription, org_id)
    live = bool(row and row.status in ("active", "trialing", "past_due"))
    numbers = await phone_pack.pack_numbers(db, org_id)
    refresh = [n.pack_refresh_at for n in numbers if n.pack_refresh_at]
    return {
        **{k: v for k, v in catalog.PHONE_PACK.items() if k not in ("lookup_key", "numbers")},
        "per_pack": catalog.PHONE_PACK["numbers"],
        "available": (await catalog.resolve_prices()).get(catalog.PHONE_PACK["key"], {}).get("status") == "ok",
        "subscribed": live and bool(row.plan_key), "helcim": subscriptions.is_helcim(row),
        "packs": (row.phone_packs or 0) if live else 0,
        "numbers": [telephony.number_to_dict(n) for n in numbers],
        "next_refresh_at": min(refresh).isoformat() if refresh else None,
        "credits": await phone_pack.credits(db, org_id),
    }


@router.get("/addons/phone-packs")
async def phone_packs(ctx: CtxDep, db: DbDep):
    return await _packs_payload(db, ctx.org.id)


@router.post("/addons/phone-packs")
async def phone_packs_set(body: PhonePacksIn, ctx: ManagerDep, db: DbDep):
    """Add or remove Fresh Number Packs. Each pack gives 10 number credits the customer spends on numbers they pick."""
    from app.services import phone_pack

    if not body.confirm:
        raise HTTPException(status_code=400, detail="Please confirm the change to your number packs.")
    row = await db.get(BillingSubscription, ctx.org.id)
    if subscriptions.is_helcim(row) or (row and (row.stripe_subscription_id or "").startswith("manual:")):
        raise HTTPException(status_code=409, detail="Number packs aren't available for plans billed outside the app yet. Contact support and we'll set it up.")
    await _guard(subscriptions.set_phone_packs(db, ctx.org.id, body.quantity, ctx.user.id))
    await phone_pack.reconcile(db, ctx.org.id)
    return await _packs_payload(db, ctx.org.id)


@router.post("/subscription/cancel")
async def cancel_subscription(ctx: ManagerDep, db: DbDep):
    await _guard(subscriptions.set_cancel(db, ctx.org.id, True))
    return await _plan_payload(db, ctx.org.id)


@router.post("/subscription/resume")
async def resume_subscription(ctx: ManagerDep, db: DbDep):
    await _guard(subscriptions.set_cancel(db, ctx.org.id, False))
    return await _plan_payload(db, ctx.org.id)


# ── Calling credits ───────────────────────────────────────────────────────────


class PackIn(BaseModel):
    pack: str
    code: str | None = None


@router.get("/credits")
async def credits_page(ctx: CtxDep, db: DbDep, limit: int = 50):
    breakdown = await credits.breakdown(db, ctx.org)
    txs = (await db.execute(select(CreditTransaction).where(CreditTransaction.org_id == ctx.org.id)
                            .order_by(CreditTransaction.created_at.desc()).limit(min(limit, 200)))).scalars().all()
    since = datetime.now(timezone.utc) - timedelta(days=30)
    by_agent = (await db.execute(
        select(CallUsage.agent_id, Agent.name, func.count(), func.sum(CallUsage.connected_seconds),
               func.sum(CallUsage.credits_deducted))
        .outerjoin(Agent, Agent.id == CallUsage.agent_id)
        .where(CallUsage.org_id == ctx.org.id, CallUsage.created_at >= since)
        .group_by(CallUsage.agent_id, Agent.name))).all()
    return {
        **breakdown, "ledger": [_tx(t) for t in txs],
        "usage_by_agent": [{"agent_id": str(a) if a else None, "agent_name": n or "Deleted agent", "calls": c,
                            "minutes": round((s or 0) / 60, 1), "credits": int(cr or 0)} for a, n, c, s, cr in by_agent],
    }


@router.get("/credits/code")
async def credits_code(code: str, ctx: CtxDep, db: DbDep):
    """A discount code typed on the credits page: percent off per pack, or not valid for this account."""
    from app.services.billing import promos

    offer = promos.code_offer(code, ctx.org)
    if offer is None:
        raise HTTPException(status_code=404, detail="That code isn't valid for this account.")
    from app.services import buying_signals

    await buying_signals.record(db, ctx, "code_applied", {"code": code.strip().lower()})
    return {"code": code.strip().lower(), "percent": offer}


@router.post("/credits/checkout")
async def credits_checkout(body: PackIn, ctx: ManagerDep, db: DbDep):
    url = await _guard(purchases.checkout_credit_pack(db, ctx.org, ctx.user.id, body.pack, body.code))
    return url if isinstance(url, dict) else {"url": url}


@router.get("/purchases/{purchase_id}")
async def purchase_status(purchase_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    p = await db.get(Purchase, purchase_id)
    if not p or p.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Purchase not found")
    return _purchase(p)


# ── Auto-recharge ─────────────────────────────────────────────────────────────


class AutoRechargeIn(BaseModel):
    enabled: bool
    pack_key: str
    threshold: int = Field(ge=1, le=100000)
    monthly_limit_cents: int = Field(ge=0, le=10_000_000)
    consent: bool = False


async def _card(db, org_id) -> dict | None:
    cid = await purchases.customer_id(db, org_id)
    if not cid or not stripe_api.ready():
        return None
    try:
        return await stripe_api.default_payment_method(cid)
    except Exception:
        return None


@router.get("/auto-recharge")
async def get_auto_recharge(ctx: CtxDep, db: DbDep):
    row = await recharge.get_config(db, ctx.org.id)
    return {**recharge.config_to_dict(row, await recharge.month_to_date_cents(db, ctx.org.id), await _card(db, ctx.org.id)),
            "max_monthly_cents": await settings_store.get(db, "auto_recharge_max_monthly_cents")}


@router.put("/auto-recharge")
async def put_auto_recharge(body: AutoRechargeIn, ctx: ManagerDep, db: DbDep):
    row = await _guard(recharge.update_config(db, ctx.org, ctx.user.id, **body.model_dump()))
    return recharge.config_to_dict(row, await recharge.month_to_date_cents(db, ctx.org.id), await _card(db, ctx.org.id))


# ── Lead lookup balance ───────────────────────────────────────────────────────


class FundsIn(BaseModel):
    amount: str


@router.get("/lookups")
async def lookups_page(ctx: CtxDep, db: DbDep):
    txs = (await db.execute(select(LookupBalanceTransaction).where(LookupBalanceTransaction.org_id == ctx.org.id)
                            .order_by(LookupBalanceTransaction.created_at.desc()).limit(200))).scalars().all()
    return {**await lookups.status(db, ctx.org), "ledger": [_ltx(t) for t in txs]}


@router.post("/lookups/checkout")
async def lookups_checkout(body: FundsIn, ctx: ManagerDep, db: DbDep):
    url = await _guard(purchases.checkout_lookup_funds(db, ctx.org, ctx.user.id, body.amount))
    return url if isinstance(url, dict) else {"url": url}


# ── Invoices & payment methods ────────────────────────────────────────────────


@router.get("/invoices")
async def invoices(ctx: CtxDep, db: DbDep):
    ours = (await db.execute(select(Purchase).where(Purchase.org_id == ctx.org.id)
                             .order_by(Purchase.created_at.desc()).limit(50))).scalars().all()
    out: dict = {"purchases": [_purchase(p) for p in ours], "invoices": [], "card": None,
                 "has_billing_profile": False, "stripe_ready": stripe_api.ready()}
    cid = await purchases.customer_id(db, ctx.org.id)
    if not cid or not stripe_api.ready():
        return out
    out["has_billing_profile"] = True
    try:
        out["card"] = await stripe_api.default_payment_method(cid)
        out["invoices"] = [{
            "id": i["id"], "number": i.get("number"), "status": i.get("status"), "total_cents": i.get("total"),
            "currency": i.get("currency"), "created": _iso(datetime.fromtimestamp(i["created"], tz=timezone.utc)),
            "hosted_url": i.get("hosted_invoice_url"), "pdf": i.get("invoice_pdf"),
        } for i in await stripe_api.list_invoices(cid)]
    except Exception as exc:
        log.warning("invoices_fetch_failed", org_id=str(ctx.org.id), error=str(exc))
        out["error"] = "Couldn't load invoices from the payment provider right now."
    return out


# ── In-app payments: saved cards, pay without leaving BlackSync ──────────────


async def _in_app_on(db, org) -> bool:
    return stripe_api.in_app_ready() and not purchases.uses_helcim(org)


@router.get("/payment-methods")
async def payment_methods(ctx: CtxDep, db: DbDep):
    """Whether cards can be added and charged in the app, the public key the card form needs, and the saved cards."""
    on = await _in_app_on(db, ctx.org)
    out = {"enabled": on, "publishable_key": stripe_api.publishable_key() if on else None, "cards": []}
    cid = await purchases.customer_id(db, ctx.org.id)
    if on and cid:
        try:
            out["cards"] = await stripe_api.list_cards(cid)
        except Exception as exc:
            log.warning("cards_fetch_failed", org_id=str(ctx.org.id), error=str(exc)[:200])
            out["error"] = "Couldn't load saved cards right now."
    return out


@router.post("/payment-methods/setup")
async def payment_method_setup(ctx: ManagerDep, db: DbDep):
    if not await _in_app_on(db, ctx.org):
        raise HTTPException(status_code=409, detail="In-app payments aren't switched on yet.")
    cid = await _guard(purchases.ensure_customer(db, ctx.org))
    return {"client_secret": await _guard(stripe_api.create_setup_intent(cid))}


async def _card_action(ctx, db, fn, payment_method_id: str):
    cid = await purchases.customer_id(db, ctx.org.id)
    if not cid or not stripe_api.ready():
        raise HTTPException(status_code=404, detail="No saved cards.")
    try:
        await fn(cid, payment_method_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        log.warning("card_action_failed", org_id=str(ctx.org.id), error=str(exc)[:200])
        raise HTTPException(status_code=502, detail="The payment provider didn't answer. Try again.")
    return await payment_methods(ctx, db)


@router.post("/payment-methods/{payment_method_id}/default")
async def payment_method_default(payment_method_id: str, ctx: ManagerDep, db: DbDep):
    return await _card_action(ctx, db, stripe_api.set_default_card, payment_method_id)


@router.delete("/payment-methods/{payment_method_id}")
async def payment_method_remove(payment_method_id: str, ctx: ManagerDep, db: DbDep):
    return await _card_action(ctx, db, stripe_api.remove_card, payment_method_id)


class PayIn(BaseModel):
    kind: str = Field(pattern="^(credit_pack|lookup_funds)$")
    key: str = Field(min_length=1, max_length=64)
    payment_method_id: str | None = Field(default=None, max_length=64)
    code: str | None = Field(default=None, max_length=64)


@router.post("/pay")
async def pay(body: PayIn, ctx: ManagerDep, db: DbDep):
    """Buy a credit pack or lead balance with a saved card, right in the app."""
    return await _guard(purchases.pay_in_app(db, ctx.org, ctx.user.id, kind=body.kind, key=body.key,
                                             payment_method=body.payment_method_id, code=body.code))


@router.post("/pay/{purchase_id}/confirm")
async def pay_confirm(purchase_id: uuid.UUID, ctx: ManagerDep, db: DbDep):
    return await _guard(purchases.confirm_in_app(db, ctx.org, purchase_id))


@router.post("/portal")
async def portal(ctx: ManagerDep, db: DbDep):
    return {"url": await _guard(subscriptions.portal_url(db, ctx.org.id))}


# ── Billing country (US = Stripe; CA/OTHER = Helcim) ──────────────────────────

class BillingCountryIn(BaseModel):
    country: str = Field(pattern="^(US|CA|OTHER)$")


@router.get("/country")
async def get_billing_country(ctx: CtxDep):
    # null = never asked; the pop-up shows until a choice is saved.
    return {"country": getattr(ctx.org, "billing_country", None)}


@router.post("/country")
async def set_billing_country(body: BillingCountryIn, ctx: ManagerDep, db: DbDep):
    """Remember where the account pays from. US (default) = Stripe; CA/OTHER = Helcim."""
    ctx.org.billing_country = body.country
    db.add(ctx.org)
    await db.commit()
    log.info("billing_country_set", org_id=str(ctx.org.id), country=body.country)
    return {"country": body.country}


# ── Helcim (HelcimPay.js): the modal reports the payment, we verify it with Helcim ─

class HelcimConfirmIn(BaseModel):
    purchase_id: uuid.UUID
    data: dict


@router.post("/helcim/confirm")
async def helcim_confirm(body: HelcimConfirmIn, ctx: ManagerDep, db: DbDep):
    status = await _guard(purchases.confirm_helcim(db, ctx.org, body.purchase_id, body.data))
    return {"status": status}


# ── Stripe webhook ────────────────────────────────────────────────────────────


@router.post("/webhook")
async def stripe_webhook(request: Request, db: DbDep):
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe_api.construct_event(payload, signature)
    except stripe_api.StripeNotConfigured:
        raise HTTPException(status_code=503, detail="Webhook not configured")
    except Exception:
        log.warning("stripe_webhook_bad_signature")
        raise HTTPException(status_code=400, detail="Invalid signature")
    try:
        result = await webhooks.process(db, event)
    except Exception:
        raise HTTPException(status_code=500, detail="Processing failed")
    log.info("stripe_webhook", event_id=event["id"], type=event["type"], result=result)
    return {"received": True, "result": result}


# ── Admin ─────────────────────────────────────────────────────────────────────


class LookupAdjust(BaseModel):
    amount_cents: int = Field(ge=-10_000_000, le=10_000_000)
    reason: str = Field(min_length=3, max_length=500)


class BillingSettingsIn(BaseModel):
    property_lookup_price_cents: int | None = Field(default=None, ge=1, le=10_000)
    clear_lookup_price: bool = False
    lookup_charge_policy: str | None = Field(default=None, pattern="^(match|completed)$")
    lookup_free_daily: int | None = Field(default=None, ge=0, le=1000)
    prospect_price_tiers: list[list[int]] | None = None
    prospect_over_tier_markup_cents: int | None = Field(default=None, ge=1, le=500)
    prospect_profile_cents: int | None = Field(default=None, ge=0, le=10_000)
    prospect_email_cents: int | None = Field(default=None, ge=0, le=10_000)
    prospect_phone_cents: int | None = Field(default=None, ge=0, le=10_000)
    prospect_deep_max_cents: int | None = Field(default=None, ge=0, le=500)
    prospect_deep_markup_cents: int | None = Field(default=None, ge=0, le=500)
    prospect_free_contacts: int | None = Field(default=None, ge=0, le=1000)
    prospect_max_per_run: int | None = Field(default=None, ge=1, le=1000)
    prospect_monthly_cap_cents: int | None = Field(default=None, ge=0, le=10_000_000)
    model_credit_rates: dict[str, float] | None = None
    premium_voice_surcharge: float | None = Field(default=None, ge=0, le=10)
    included_phone_numbers: int | None = Field(default=None, ge=0, le=100)
    phone_minute_fee: float | None = Field(default=None, ge=0, le=5)
    free_test_minutes: int | None = Field(default=None, ge=0, le=600)
    min_ai_billable_seconds: int | None = Field(default=None, ge=0, le=120)
    auto_recharge_max_monthly_cents: int | None = Field(default=None, ge=0, le=10_000_000)
    no_plan_entitlements: str | None = Field(default=None, pattern="^(solo|growth|teams|managed)$")
    radar_plans: list[str] | None = None
    sales_booking_url: str | None = Field(default=None, pattern=r"^https://\S+$", max_length=500)
    onboarding_booking_url: str | None = Field(default=None, pattern=r"^https://\S+$", max_length=500)
    expert_booking_url: str | None = Field(default=None, pattern=r"^https://\S+$", max_length=500)
    reason: str = Field(default="Updated billing settings", max_length=500)


class CreatePriceIn(BaseModel):
    confirm: bool = False


@admin_router.get("/billing/orgs/{org_id}")
async def admin_org_billing(org_id: uuid.UUID, _: AdminDep, db: DbDep):
    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    since = datetime.now(timezone.utc) - timedelta(days=30)
    usage = (await db.execute(select(func.count(), func.coalesce(func.sum(CallUsage.connected_seconds), 0),
                                     func.coalesce(func.sum(CallUsage.credits_deducted), 0),
                                     func.coalesce(func.sum(CallUsage.shortfall), 0))
                              .where(CallUsage.org_id == org.id, CallUsage.created_at >= since))).one()
    ledger = (await db.execute(select(LookupBalanceTransaction).where(LookupBalanceTransaction.org_id == org.id)
                               .order_by(LookupBalanceTransaction.created_at.desc()).limit(100))).scalars().all()
    lookup_spend = (await db.execute(select(func.coalesce(func.sum(LookupBalanceTransaction.amount_cents), 0)).where(
        LookupBalanceTransaction.org_id == org.id, LookupBalanceTransaction.kind.in_(("lookup", "prospect")),
        LookupBalanceTransaction.created_at >= since))).scalar_one()
    ps = (await db.execute(select(Purchase).where(Purchase.org_id == org.id).order_by(Purchase.created_at.desc())
                           .limit(25))).scalars().all()
    audits = (await db.execute(select(BillingAudit).where(BillingAudit.org_id == org.id)
                               .order_by(BillingAudit.created_at.desc()).limit(25))).scalars().all()
    ar = await db.get(AutoRecharge, org.id)
    return {
        "plan": await _plan_payload(db, org.id),
        "credits": await credits.breakdown(db, org),
        "lookups": await lookups.status(db, org),
        "phones": await subscriptions.phone_summary(db, org.id),
        "usage_30d": {"calls": usage[0], "minutes": round(int(usage[1]) / 60, 1), "credits": int(usage[2]),
                      "shortfall": int(usage[3]), "lookup_spend_cents": -int(lookup_spend)},
        "purchases": [_purchase(p) for p in ps],
        "wallet_ledger": [_ltx(t, admin=True) for t in ledger],
        "auto_recharge": recharge.config_to_dict(ar, await recharge.month_to_date_cents(db, org.id), None) if ar else None,
        "audit": [{"admin_id": str(a.admin_id) if a.admin_id else None, "target": a.target, "previous": a.previous,
                   "adjustment": a.adjustment, "new": a.new, "reason": a.reason, "at": _iso(a.created_at)} for a in audits],
        "stripe_customer": await purchases.customer_id(db, org.id),
        "entitlements": await entitlements.summary(db, org),
        "managed_onboarding": org.managed_onboarding,
        "subscription": await _sub_detail(db, org.id),
    }


async def _sub_detail(db, org_id: uuid.UUID) -> dict | None:
    row = await db.get(BillingSubscription, org_id)
    if row is None:
        return None
    return {"id": row.stripe_subscription_id, "status": row.status, "plan_key": row.plan_key,
            "price_id": row.price_id, "agent_slots": row.agent_slots or 0, "phone_quantity": row.phone_quantity,
            "custom_credits": row.custom_credits, "cancel_at_period_end": row.cancel_at_period_end,
            "current_period_end": _iso(row.current_period_end), "updated_at": _iso(row.updated_at)}


# ── Admin: entitlement overrides, Managed, quotes ─────────────────────────────


class OverrideIn(BaseModel):
    key: str
    value: int | bool | str | None = None
    reason: str = Field(min_length=3, max_length=500)
    expires_at: datetime | None = None


async def _org_or_404(db, org_id: uuid.UUID) -> Organization:
    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    return org


@admin_router.post("/billing/orgs/{org_id}/overrides", status_code=201)
async def admin_add_override(org_id: uuid.UUID, body: OverrideIn, admin: AdminDep, db: DbDep):
    """Grant a temporary or permanent entitlement change (audited, revocable)."""
    org = await _org_or_404(db, org_id)
    if body.key not in entitlements.OVERRIDE_KEYS:
        raise HTTPException(status_code=400, detail=f"Key must be one of {', '.join(entitlements.OVERRIDE_KEYS)}.")
    if body.key == "plan":
        raise HTTPException(status_code=400, detail="Use Manage Plan to change an account's access plan.")
    value = body.value
    if body.key == "plan" and value not in catalog.PLANS:
        raise HTTPException(status_code=400, detail="Pick a plan.")
    if body.key in entitlements.NUMERIC and value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
        raise HTTPException(status_code=400, detail="Enter a whole number (or leave empty for unlimited).")
    if body.key in entitlements.FLAGS:
        value = bool(value)
    expires = body.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires is not None and expires <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="The end date is in the past.")
    before = (await entitlements.effective(db, org))["limits"].get(body.key) if body.key != "plan" else None
    row = EntitlementOverride(org_id=org.id, key=body.key, value=value, reason=body.reason, expires_at=expires,
                              created_by=admin.id)
    db.add(row)
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="entitlements", previous=f"{body.key}={before}"[:64],
                        adjustment="override", new=f"{body.key}={value}"[:64],
                        reason=body.reason + (f" (until {expires.date().isoformat()})" if expires else "")))
    await db.commit()
    return entitlements.override_to_dict(row)


@admin_router.delete("/billing/orgs/{org_id}/overrides/{override_id}")
async def admin_revoke_override(org_id: uuid.UUID, override_id: uuid.UUID, admin: AdminDep, db: DbDep):
    row = await db.get(EntitlementOverride, override_id)
    if not row or row.org_id != org_id:
        raise HTTPException(status_code=404, detail="Override not found")
    if row.revoked_at is None:
        row.revoked_at, row.revoked_by = datetime.now(timezone.utc), admin.id
        db.add(BillingAudit(admin_id=admin.id, org_id=org_id, target="entitlements", previous=f"{row.key}={row.value}"[:64],
                            adjustment="revoked", new="", reason=f"Override revoked ({row.reason})"[:500]))
        await db.commit()
    return entitlements.override_to_dict(row)


# ── Admin: a plan paid outside the app (payment link, invoice...) ──────────


class ManualPlanIn(BaseModel):
    plan_key: str
    start_date: str  # YYYY-MM-DD: the first billing day; credits then renew on that day each month
    credits_per_month: int | None = Field(default=None, ge=0, le=1_000_000)  # empty: the plan's included credits
    note: str = Field(default="", max_length=300)


@admin_router.post("/billing/orgs/{org_id}/manual-plan")
async def admin_set_manual_plan(org_id: uuid.UUID, body: ManualPlanIn, admin: AdminDep, db: DbDep):
    """Put an account on a plan it paid for outside the app, from a start date. Included credits are granted on
    that date and every month after on the same day."""
    from datetime import date as _date

    from app.services.billing import manual_plans

    org = await _org_or_404(db, org_id)
    try:
        start = _date.fromisoformat(body.start_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Pick a start date.")
    if start.year < 2020:
        raise HTTPException(status_code=400, detail="Pick a start date.")
    before = await db.get(BillingSubscription, org.id)
    previous = f"{before.plan_key} ({before.status})" if before else "none"
    try:
        row = await manual_plans.set_plan(db, org, body.plan_key, start, credits_per_month=body.credits_per_month)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="plan", previous=previous[:64], adjustment="manual",
                        new=f"{body.plan_key} from {start.isoformat()}"[:64],
                        reason=(body.note.strip() or "Plan paid outside the app")[:500]))
    await db.commit()
    return {"plan": row.plan_key, "status": row.status, "start_date": start.isoformat(),
            "next_renewal": _iso(row.current_period_end), "credits_per_month": row.custom_credits,
            "credits_balance": (await db.get(Organization, org.id)).credits_balance}


@admin_router.delete("/billing/orgs/{org_id}/manual-plan")
async def admin_end_manual_plan(org_id: uuid.UUID, admin: AdminDep, db: DbDep, now: bool = False):
    """End a manual plan at the end of its current cycle (or right away with ?now=true)."""
    from app.services.billing import manual_plans

    org = await _org_or_404(db, org_id)
    row = await manual_plans.end_plan(db, org, now=now)
    if row is None:
        raise HTTPException(status_code=404, detail="This account has no plan set up by hand.")
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="plan", previous=f"{row.plan_key} (manual)"[:64],
                        adjustment="ended" if now else "ends at cycle end", new=row.status, reason="Manual plan ended"))
    await db.commit()
    return {"status": row.status, "cancel_at_period_end": row.cancel_at_period_end, "ends": _iso(row.current_period_end)}


# ── Admin: Manage Plan (access tier without touching Stripe or credits) ──────


async def _plan_view(db, org: Organization) -> dict:
    from app.models.account import Membership, User

    eff = await entitlements.effective(db, org)
    owner = (await db.execute(select(User).join(Membership, Membership.user_id == User.id)
                              .where(Membership.org_id == org.id, Membership.role == "owner")
                              .order_by(Membership.created_at).limit(1))).scalar_one_or_none()
    row = await db.get(BillingSubscription, org.id)
    history = (await db.execute(select(BillingAudit).where(BillingAudit.org_id == org.id, BillingAudit.target == "plan")
                                .order_by(BillingAudit.created_at.desc()).limit(20))).scalars().all()
    plan_ov = next((o for o in reversed(await entitlements.active_overrides(db, org.id)) if o.key == "plan"), None)
    return {
        "org": {"id": str(org.id), "name": org.name,
                "owner": {"name": owner.full_name, "email": owner.email} if owner else None},
        "billing": eff["billing"], "subscription_id": row.stripe_subscription_id if row else None,
        "current_period_end": _iso(row.current_period_end) if row else None,
        "effective": {"plan": eff["limits_plan"], "name": catalog.PLANS.get(eff["limits_plan"], {}).get("name"),
                      "source": eff["source"], "unlimited": eff["unlimited"], "limits": eff["limits"]},
        "controlled_by": "admin_override" if plan_ov else ("stripe" if eff["billing"]["live"] else "no_plan"),
        "override": ({"id": str(plan_ov.id), "mode": plan_ov.mode or "manual", "plan": plan_ov.value, "reason": plan_ov.reason,
                      "expires_at": _iso(plan_ov.expires_at), "assigned_at": _iso(plan_ov.created_at),
                      "assigned_by": str(plan_ov.created_by) if plan_ov.created_by else None} if plan_ov else None),
        "assigned_at": _iso(plan_ov.created_at) if plan_ov else (_iso(row.updated_at) if row else _iso(org.created_at)),
        "credits_balance": None if org.unlimited_credits else (await credits.breakdown(db, org))["balance"],
        "plans": [{"key": k, "name": catalog.PLANS[k]["name"], "amount_cents": catalog.PLANS[k]["amount_cents"]}
                  for k in catalog.PLAN_ORDER],
        "history": [{"previous": a.previous, "change": a.adjustment, "new": a.new, "reason": a.reason,
                     "admin_id": str(a.admin_id) if a.admin_id else None, "at": _iso(a.created_at)} for a in history],
    }


@admin_router.get("/billing/orgs/{org_id}/plan")
async def admin_plan(org_id: uuid.UUID, _: AdminDep, db: DbDep):
    return await _plan_view(db, await _org_or_404(db, org_id))


class PlanAssignIn(BaseModel):
    # billing = access follows the paid subscription; manual = a different tier than the one paid for;
    # complimentary = plan access without a subscription.
    mode: str = Field(pattern="^(billing|manual|complimentary)$")
    plan: str | None = None
    expires_at: datetime | None = None
    reason: str = Field(default="", max_length=500)


@admin_router.put("/billing/orgs/{org_id}/plan")
async def admin_assign_plan(org_id: uuid.UUID, body: PlanAssignIn, admin: AdminDep, db: DbDep):
    """Assign an access plan. Never creates or changes a Stripe subscription, invoice or charge,
    and never adds or removes calling credits."""
    org = await _org_or_404(db, org_id)
    expires = body.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if body.mode != "billing":
        if body.plan not in catalog.PLAN_ORDER:
            raise HTTPException(status_code=400, detail="Pick a plan.")
        if expires is not None and expires <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="The end date is in the past.")
    try:
        await entitlements.set_plan_override(db, org, admin.id, mode=body.mode, plan=body.plan,
                                             expires_at=expires if body.mode != "billing" else None, reason=body.reason.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info("admin_plan_assigned", org_id=str(org.id), mode=body.mode, plan=body.plan, by=str(admin.id))
    return await _plan_view(db, org)


class ManagedIn(BaseModel):
    amount_cents: int = Field(default=79700, ge=79700, le=10_000_000)
    credits: int = Field(default=1500, ge=0, le=1_000_000)
    note: str = Field(default="", max_length=500)


@admin_router.post("/billing/orgs/{org_id}/managed-checkout")
async def admin_managed_checkout(org_id: uuid.UUID, body: ManagedIn, admin: AdminDep, db: DbDep):
    """After the discovery call: a Stripe Checkout link for this account's Managed plan (send it to the customer)."""
    org = await _org_or_404(db, org_id)
    url = await _guard(purchases.managed_checkout(db, org, admin.id, amount_cents=body.amount_cents, credits=body.credits))
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="managed", previous="",
                        adjustment="checkout_link", new=f"${body.amount_cents / 100:.2f}/mo {body.credits}cr"[:64],
                        reason=body.note or "Managed plan payment link created"))
    await db.commit()
    return {"url": url}


class QuoteIn(BaseModel):
    description: str = Field(min_length=3, max_length=500)
    amount_cents: int = Field(ge=100, le=10_000_000)
    days_until_due: int = Field(default=7, ge=1, le=60)


@admin_router.post("/billing/orgs/{org_id}/quote")
async def admin_quote(org_id: uuid.UUID, body: QuoteIn, admin: AdminDep, db: DbDep):
    """A one-off invoice for a custom build or extra work — the customer pays it from Stripe's page."""
    org = await _org_or_404(db, org_id)
    cid = await _guard(purchases.ensure_customer(db, org))
    inv = await _guard(stripe_api.create_quote_invoice(
        customer=cid, amount_cents=body.amount_cents, description=body.description, days_until_due=body.days_until_due,
        metadata={"org_id": str(org.id), "purchase_type": "service_quote", "created_by_admin": str(admin.id)},
        idempotency_key=f"bs-quote-{org.id}-{uuid.uuid4().hex[:10]}"))
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="quote", previous="", adjustment="invoice",
                        new=f"{inv.get('id')} ${body.amount_cents / 100:.2f}"[:64], reason=body.description))
    await db.commit()
    return {"invoice_id": inv.get("id"), "url": inv.get("hosted_invoice_url"), "status": inv.get("status")}


class OnboardingIn(BaseModel):
    status: str | None = Field(default=None, pattern="^(needed|scheduled|done)$")


@admin_router.patch("/billing/orgs/{org_id}/onboarding")
async def admin_onboarding(org_id: uuid.UUID, body: OnboardingIn, admin: AdminDep, db: DbDep):
    org = await _org_or_404(db, org_id)
    before = org.managed_onboarding
    org.managed_onboarding = body.status
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="managed", previous=str(before or ""),
                        adjustment="onboarding", new=str(body.status or ""), reason="Managed onboarding status"))
    await db.commit()
    return {"managed_onboarding": org.managed_onboarding}


@admin_router.get("/billing/managed")
async def admin_managed_accounts(_: AdminDep, db: DbDep):
    """Accounts on (or onboarding to) Managed, and anyone over a plan limit."""
    rows = (await db.execute(select(Organization).where(Organization.managed_onboarding.isnot(None))
                             .order_by(Organization.updated_at.desc()).limit(200))).scalars().all()
    subs = (await db.execute(select(BillingSubscription).where(BillingSubscription.plan_key == "managed"))).scalars().all()
    ids = {r.id for r in rows}
    extra = [await db.get(Organization, s_.org_id) for s_ in subs if s_.org_id not in ids]
    return {"accounts": [{"org_id": str(o.id), "name": o.name, "managed_onboarding": o.managed_onboarding,
                          "plan": (await _plan_payload(db, o.id))} for o in [*rows, *[e for e in extra if e]]]}


@admin_router.post("/orgs/{org_id}/lookup-balance")
async def admin_lookup_adjust(org_id: uuid.UUID, body: LookupAdjust, admin: AdminDep, db: DbDep):
    org = await db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Account not found")
    if body.amount_cents == 0:
        raise HTTPException(status_code=400, detail="Enter a non-zero amount.")
    before = org.lookup_balance_cents or 0
    applied = await purchases.add_lookup_funds(db, org, body.amount_cents, kind="adjustment", note=body.reason,
                                               created_by=admin.id)
    db.add(BillingAudit(admin_id=admin.id, org_id=org.id, target="lookup_balance", previous=str(before),
                        adjustment=f"{applied:+d}", new=str(org.lookup_balance_cents or 0), reason=body.reason))
    await db.commit()
    return {"balance_cents": org.lookup_balance_cents or 0, "applied_cents": applied}


@admin_router.get("/billing/settings")
async def admin_billing_settings(_: AdminDep, db: DbDep):
    return {**await settings_store.get_all(db), "stripe_ready": stripe_api.ready(),
            "webhook_ready": bool(stripe_api.webhook_secret()),
            "included_credits_rollover": settings.included_credits_rollover}


@admin_router.patch("/billing/settings")
async def admin_update_billing_settings(body: BillingSettingsIn, admin: AdminDep, db: DbDep):
    changes = body.model_dump(exclude_none=True, exclude={"reason", "clear_lookup_price"})
    if body.clear_lookup_price:
        changes["property_lookup_price_cents"] = None
    if "radar_plans" in changes:
        plans = [p for p in dict.fromkeys(changes["radar_plans"]) if p in catalog.PLAN_ORDER]
        if len(plans) != len(changes["radar_plans"]):
            raise HTTPException(status_code=400, detail="Radar plans must be from: " + ", ".join(catalog.PLAN_ORDER))
        changes["radar_plans"] = plans
    if "prospect_price_tiers" in changes:
        from app.services.billing import wallet
        try:
            changes["prospect_price_tiers"] = wallet.validate_tiers(changes["prospect_price_tiers"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if "model_credit_rates" in changes:
        rates = {k.strip(): float(v) for k, v in changes["model_credit_rates"].items() if k.strip()}
        if not rates or any(v <= 0 or v > 20 for v in rates.values()):
            raise HTTPException(status_code=400, detail="Rates must be between 0 and 20 credits per minute.")
        changes["model_credit_rates"] = rates
    for key, value in changes.items():
        await settings_store.set_value(db, key, value, admin.id, reason=body.reason or "Updated billing settings")
    await db.commit()
    return await admin_billing_settings(admin, db)


@admin_router.get("/billing/catalog")
async def admin_catalog(_: AdminDep):
    prices = await _guard(catalog.resolve_prices(force=True))
    return {"stripe_ready": stripe_api.ready(), "items": [
        {"kind": kind, "key": item["key"], "name": item["name"], "amount_cents": item["amount_cents"],
         "lookup_key": item["lookup_key"], "type": expected, **prices.get(item["key"], {})}
        for kind, item, expected in catalog.all_items()]}


@admin_router.post("/billing/catalog/{key}/create")
async def admin_create_price(key: str, body: CreatePriceIn, admin: AdminDep):
    """Create a missing Stripe product+price — only after an admin explicitly confirms."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Confirm creating this price in Stripe.")
    found = next(((kind, item, exp) for kind, item, exp in catalog.all_items() if item["key"] == key), None)
    if not found:
        raise HTTPException(status_code=404, detail="Unknown catalog item")
    kind, item, expected = found
    prices = await _guard(catalog.resolve_prices(force=True))
    status = prices.get(key, {}).get("status")
    if status != "missing":
        raise HTTPException(status_code=409, detail="This item already has a Stripe price — nothing was created.")
    if item.get("legacy"):
        raise HTTPException(status_code=409, detail="Legacy plans aren't sold — nothing was created.")
    reuse = prices.get(item.get("reuse_product_of") or "", {}).get("product")
    price = await _guard(stripe_api.create_price(
        name=f"BlackSync {item['name']}" if kind != "lookup_funds" else f"BlackSync lead lookup funds {item['name']}",
        amount_cents=item["amount_cents"], lookup_key=item["lookup_key"], product_id=reuse,
        recurring_interval=item.get("interval") if expected == "recurring" else None))
    catalog.invalidate()
    log.info("stripe_price_created", key=key, price=price.get("id"), by=str(admin.id))
    return {"price_id": price.get("id")}


@admin_router.get("/billing/failures")
async def admin_failures(_: AdminDep, db: DbDep):
    return await webhooks.recent_failures(db)


# ── Admin: connect Stripe from the portal ─────────────────────────────────────


class StripeConnectIn(BaseModel):
    secret_key: str = Field(min_length=20, max_length=300)


def _mask(key: str) -> str:
    return f"{key[:8]}…{key[-4:]}" if key else ""


@admin_router.get("/billing/stripe")
async def stripe_connection(_: AdminDep):
    from app.services import secret_store

    key = stripe_api.secret_key()
    return {
        "connected": bool(key),
        "source": "environment" if settings.stripe_secret_key else ("portal" if key else None),
        "mode": "live" if "_live_" in key else ("test" if key else None),
        "key_hint": _mask(key),
        "account_name": secret_store.get("stripe_account_name") or None,
        "webhook_ready": bool(stripe_api.webhook_secret()),
        "webhook_url": purchases.app_url("/api/billing/webhook"),
        "can_store": secret_store.available(),
        "publishable_hint": _mask(stripe_api.publishable_key()),
        "in_app_ready": stripe_api.in_app_ready(),
    }


class PublishableKeyIn(BaseModel):
    publishable_key: str = Field(min_length=20, max_length=300)


@admin_router.post("/billing/stripe/publishable")
async def set_stripe_publishable(body: PublishableKeyIn, admin: AdminDep, db: DbDep):
    """The public key for the in-app card form. It must be from the same Stripe mode as the secret key."""
    from app.services import secret_store

    key = body.publishable_key.strip()
    if not key.startswith(("pk_live_", "pk_test_")):
        raise HTTPException(status_code=400, detail="That isn't a publishable key (it starts with pk_live_ or pk_test_).")
    if settings.stripe_publishable_key:
        raise HTTPException(status_code=409, detail="Set by the STRIPE_PUBLISHABLE_KEY environment variable — change it there.")
    secret = stripe_api.secret_key()
    if secret and stripe_api.key_mode(secret) != stripe_api.key_mode(key):
        raise HTTPException(status_code=400, detail=f"Stripe is connected in {stripe_api.key_mode(secret)} mode: "
                                                    f"use the pk_{stripe_api.key_mode(secret)}_ key.")
    if not secret_store.available():
        raise HTTPException(status_code=503, detail="Secure storage isn't set up on the server (SECRETS_ENCRYPTION_KEY).")
    await secret_store.put(db, "stripe_publishable_key", key)
    db.add(BillingAudit(admin_id=admin.id, target="pricing", previous="", adjustment="stripe_publishable_set",
                        new=_mask(key)[:64], reason="In-app payments key saved"))
    await db.commit()
    return await stripe_connection(admin)


@admin_router.get("/billing/treg")
async def treg_connection(_: AdminDep):
    """Prospector's data key (Treg): where it comes from, without showing it."""
    from app.services import prospector, secret_store

    key = prospector.api_key()
    return {"connected": bool(key), "source": "environment" if settings.treg_api_key else ("portal" if key else None),
            "key_hint": _mask(key), "can_store": secret_store.available()}


class TregKeyIn(BaseModel):
    api_key: str = Field(min_length=10, max_length=300)


@admin_router.post("/billing/treg")
async def connect_treg(body: TregKeyIn, admin: AdminDep, db: DbDep):
    """Check the key with Treg (its balance), then store it encrypted."""
    import httpx

    from app.services import secret_store

    key = body.api_key.strip()
    if settings.treg_api_key:
        raise HTTPException(status_code=409, detail="The key is set by the TREG_API_KEY environment variable — change it there.")
    if not secret_store.available():
        raise HTTPException(status_code=503, detail="Secure storage isn't set up on the server (SECRETS_ENCRYPTION_KEY).")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get("https://treg.to/billing", headers={"X-Treg-Token": key})
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Treg didn't answer. Try again in a minute.")
    if r.status_code != 200:
        raise HTTPException(status_code=400, detail="Treg rejected that key. Copy it again from treg.to.")
    await secret_store.put(db, "treg_api_key", key)
    db.add(BillingAudit(admin_id=admin.id, target="pricing", previous="", adjustment="treg_connected",
                        new=_mask(key)[:64], reason="Prospector data key saved"))
    await db.commit()
    return {**await treg_connection(admin), "balance_usd": (r.json() or {}).get("balance_usd")}


@admin_router.delete("/billing/treg")
async def disconnect_treg(admin: AdminDep, db: DbDep):
    from app.services import secret_store

    await secret_store.remove(db, "treg_api_key")
    db.add(BillingAudit(admin_id=admin.id, target="pricing", previous="", adjustment="treg_removed", new="",
                        reason="Prospector data key removed"))
    await db.commit()
    return await treg_connection(admin)


@admin_router.post("/billing/stripe")
async def connect_stripe(body: StripeConnectIn, admin: AdminDep, db: DbDep):
    """Check the key with Stripe, create the webhook endpoint, then store both encrypted."""
    from app.services import secret_store

    key = body.secret_key.strip()
    if not key.startswith(("sk_live_", "sk_test_", "rk_live_", "rk_test_")):
        raise HTTPException(status_code=400, detail="That doesn't look like a Stripe secret key (it starts with sk_live_ or sk_test_).")
    if settings.stripe_secret_key:
        raise HTTPException(status_code=409, detail="Stripe is set by the STRIPE_SECRET_KEY environment variable — change it there.")
    if not secret_store.available():
        raise HTTPException(status_code=503, detail="Secure storage isn't set up on the server (SECRETS_ENCRYPTION_KEY).")
    try:
        account = await stripe_api.inspect_key(key)
    except Exception as exc:
        log.warning("stripe_connect_rejected", error_type=exc.__class__.__name__)
        raise HTTPException(status_code=400, detail="Stripe rejected that key. Copy the secret key again from Developers → API keys.")
    webhook_note = None
    try:
        hook = await stripe_api.ensure_webhook(key, purchases.app_url("/api/billing/webhook"), sorted(webhooks.HANDLED))
        await secret_store.put(db, "stripe_webhook_secret", hook["secret"])
        await secret_store.put(db, "stripe_webhook_id", hook["id"])
    except Exception as exc:
        log.warning("stripe_webhook_create_failed", error=str(exc))
        webhook_note = "The key works, but the webhook couldn't be created automatically (the key may lack webhook permission)."
    await secret_store.put(db, "stripe_secret_key", key)
    await secret_store.put(db, "stripe_account_name", str(account.get("name") or ""))
    db.add(BillingAudit(admin_id=admin.id, target="pricing", previous="", adjustment="stripe_connected",
                        new=_mask(key)[:64], reason=f"Stripe connected ({account.get('id')})"))
    await db.commit()
    catalog.invalidate()
    log.info("stripe_connected", account=account.get("id"), mode="live" if "_live_" in key else "test", by=str(admin.id))
    return {**await stripe_connection(admin), "warning": webhook_note}


@admin_router.delete("/billing/stripe")
async def disconnect_stripe(admin: AdminDep, db: DbDep):
    from app.services import secret_store

    if settings.stripe_secret_key:
        raise HTTPException(status_code=409, detail="Stripe is set by the STRIPE_SECRET_KEY environment variable — remove it there.")
    key, hook_id = secret_store.get("stripe_secret_key"), secret_store.get("stripe_webhook_id")
    if key and hook_id:
        await stripe_api.delete_webhook(key, hook_id)
    for name in ("stripe_secret_key", "stripe_webhook_secret", "stripe_webhook_id", "stripe_account_name"):
        await secret_store.remove(db, name)
    db.add(BillingAudit(admin_id=admin.id, target="pricing", previous=_mask(key)[:64], adjustment="stripe_disconnected",
                        new="", reason="Stripe disconnected"))
    await db.commit()
    catalog.invalidate()
    return await stripe_connection(admin)
