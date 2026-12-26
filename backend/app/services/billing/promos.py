"""
Black Friday 2026 (Nov 26 - Nov 30, 11:59 PM Pacific).

- Calling credits: discount codes BLACKFRIDAY30 / BLACKFRIDAY35 (see call_corrections.create_black_friday_codes)
  and Stripe payment links with BF30 / BF35 prefilled. Payment-link purchases are matched to the account by
  client_reference_id (the org id, added to each link in the email) or the buyer's email (handle_payment_link).
- Skip traces (Lead Finder lookups): 20 free for the accounts that get the email, and anyone who buys a credit
  pack during the sale is topped up to 50 free in total.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import structlog
from sqlalchemy import select

log = structlog.get_logger(__name__)

SALE_ENDS = datetime.fromtimestamp(1796111999, tz=timezone.utc)  # Mon Nov 30 2026, 11:59:59 PM Pacific
FREE_SKIP_TRACES, BUYER_SKIP_TRACES = 20, 50
FREE_NOTE = "Black Friday: 20 free skip traces"
BUYER_NOTE = "Black Friday: free skip traces with your credit purchase"
# List price of each credit pack (cents) -> pack key: a payment link's price is matched by amount.
# List and Black Friday sale prices (the sale payment links sell fixed discounted prices).
_PACK_BY_AMOUNT = {2900: "credits_75", 13900: "credits_500", 26000: "credits_1000",
                   2030: "credits_75", 9035: "credits_500", 16900: "credits_1000"}


def sale_on(now: datetime | None = None) -> bool:
    return (now or datetime.now(timezone.utc)) <= SALE_ENDS


async def _given(db, org_id, note: str) -> int:
    from app.models.lead_finder import LeadCreditTransaction

    rows = (await db.execute(select(LeadCreditTransaction.amount).where(
        LeadCreditTransaction.org_id == org_id, LeadCreditTransaction.note == note))).scalars().all()
    return sum(rows)


async def grant_free_skip_traces(db, org) -> int:
    """20 free skip traces, once per account. Returns how many were added now. Commits."""
    from app.services import lead_finder as lf

    if await _given(db, org.id, FREE_NOTE):
        return 0
    await lf.grant_credits(db, org, FREE_SKIP_TRACES, FREE_NOTE)
    return FREE_SKIP_TRACES


async def buyer_skip_traces(db, org) -> int:
    """A credit pack bought during the sale: top the account's Black Friday skip traces up to 50, once. Commits."""
    from app.services import lead_finder as lf

    if not sale_on() or await _given(db, org.id, BUYER_NOTE):
        return 0
    add = BUYER_SKIP_TRACES - await _given(db, org.id, FREE_NOTE)
    if add > 0:
        await lf.grant_credits(db, org, add, BUYER_NOTE)
        log.info("black_friday_buyer_skip_traces", org_id=str(org.id), added=add)
    return max(0, add)


async def _org_for_link_session(db, session: dict):
    from app.models.account import Membership, Organization, User

    ref = (session.get("client_reference_id") or "").strip()
    try:
        org = await db.get(Organization, uuid.UUID(ref)) if ref else None
    except ValueError:
        org = None
    if org is not None:
        return org
    from app.services.billing import purchases

    if (org_id := await purchases.org_for_customer(db, session.get("customer"))) is not None:
        return await db.get(Organization, org_id)
    email = ((session.get("customer_details") or {}).get("email") or session.get("customer_email") or "").strip().lower()
    if not email:
        return None
    from sqlalchemy import func

    org_ids = (await db.execute(select(Membership.org_id).join(User, User.id == Membership.user_id)
                                .where(func.lower(User.email) == email))).scalars().all()
    return await db.get(Organization, org_ids[0]) if len(set(org_ids)) == 1 else None


async def handle_payment_link(db, etype: str, session: dict) -> uuid.UUID | None:
    """A credit pack bought through a Stripe payment link (no BlackSync checkout behind it): find the account and
    the pack, record the purchase and grant the credits. Idempotent on the checkout session id. Caller commits."""
    from app.models.billing import Purchase
    from app.services.billing import catalog, purchases, stripe_api

    if session.get("mode") != "payment" or etype not in ("checkout.session.completed",
                                                         "checkout.session.async_payment_succeeded"):
        return None
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return None  # a delayed payment method: async_payment_succeeded follows
    existing = (await db.execute(select(Purchase).where(Purchase.stripe_checkout_session_id == session["id"])))\
        .scalar_one_or_none()
    pack_key = None
    for item in await stripe_api.session_line_items(session["id"]):
        price = item.get("price") or {}
        pack_key = next((k for k, p in catalog.CREDIT_PACKS.items() if p.get("price_id") == price.get("id")), None) \
            or _PACK_BY_AMOUNT.get(int(price.get("unit_amount") or 0))
        if pack_key:
            break
    if pack_key is None:
        log.warning("payment_link_not_a_credit_pack", session=session["id"])
        return None
    org = await _org_for_link_session(db, session)
    if org is None:
        log.error("payment_link_no_account", session=session["id"], pack=pack_key)
        await _tell_sales(session, pack_key)
        return None
    pack = catalog.CREDIT_PACKS[pack_key]
    p = existing or Purchase(org_id=org.id, kind="credit_pack", pack_key=pack_key,
                             amount_cents=int(session.get("amount_total") or pack["amount_cents"]),
                             credits=pack["credits"], status="pending", stripe_checkout_session_id=session["id"])
    if existing is None:
        db.add(p)
        await db.flush()
    pi = session.get("payment_intent")
    pi = pi.get("id") if isinstance(pi, dict) else pi
    if await purchases.fulfill(db, p.id, payment_intent=pi, org_id=p.org_id):  # also tops up the skip traces
        log.info("payment_link_fulfilled", org_id=str(org.id), pack=pack_key, session=session["id"])
    return org.id


async def _tell_sales(session: dict, pack_key: str) -> None:
    """A paid payment link we couldn't match to an account: someone must add the credits by hand."""
    from app.services.email import send_email

    who = (session.get("customer_details") or {}).get("email") or "unknown"
    try:
        await send_email("sales@blacksync.ai", f"Payment link purchase needs an account: {who}",
                         f"<p>A Black Friday payment link was paid but didn't match a BlackSync account.</p>"
                         f"<p>Buyer: {who}<br>Pack: {pack_key}<br>Stripe checkout session: {session['id']}</p>"
                         f"<p>Add the credits to their account by hand.</p>",
                         kind="billing_alert", idempotency_key=f"paylink-unmatched-{session['id']}")
    except Exception as exc:
        log.warning("payment_link_alert_failed", error=str(exc)[:160])


# Accounts sent the Black Friday email (Nov 26): 20 free skip traces each, once.
EMAILED_ORGS = (
    "bf47671e-d227-4677-b156-edb36aec8ea5",  # PorchLight Bay Area
    "1c48dce6-d76b-4897-8986-7e996d9ba01c",  # Compass Multi Family SF
    "c001622a-1c9c-45a2-a9fc-2fedbd0fc921",  # Your Home Sold Guaranteed (Maxwell)
    "1e8e2946-c77f-4b3b-b52b-7b2f04dd597b",  # William Raveis (Todd)
    "5a76a8d9-c679-415a-8af9-7534b918089a",  # May Group of Coldwell Banker
    "2a737b25-174e-4756-a478-29495520d972",  # Brad Roth Group
    "d0ce0a2b-bc1d-4146-bf01-ba2e618f808e",  # Lions Gate Real Estate
    "0d4066eb-b81a-43b7-a85e-c3d0fe7ff45a",  # Monettes (Marissa)
    "efb93378-45ce-4386-b316-423a7a21b1b1",  # Next Campus
)
GRANT_RESULT: dict = {}


async def grant_emailed_orgs() -> dict:
    """Startup job: the 20 free skip traces the email promises (safe to run on every restart)."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization

    if not sale_on():
        return GRANT_RESULT
    for org_id in EMAILED_ORGS:
        async with AsyncSessionLocal() as db:
            org = await db.get(Organization, uuid.UUID(org_id))
            if org is None:
                GRANT_RESULT[org_id[:8]] = "missing"
                continue
            await grant_free_skip_traces(db, org)
            await db.refresh(org, ["lead_credits_balance"])
            GRANT_RESULT[org.name[:30]] = org.lead_credits_balance or 0
    return GRANT_RESULT



# ── In-app codes (typed on Billing & Usage → Calling Credits) ─────────────────
# Stripe can't give one code different percentages per pack, so these are applied by BlackSync at checkout:
# code -> percent off per pack, and the accounts allowed to use it (None = anyone).
APP_CODES: dict[str, dict] = {
    "maxwell": {
        "percent": {"credits_75": 30, "credits_500": 30, "credits_1000": 30},
        "orgs": {"c001622a-1c9c-45a2-a9fc-2fedbd0fc921"},  # Your Home Sold Guaranteed Realty (Maxwell)
    },
}


def code_offer(code: str | None, org) -> dict | None:
    """{pack_key: percent} for a code this account may use, else None."""
    entry = APP_CODES.get((code or "").strip().lower())
    if not entry or (entry["orgs"] is not None and str(org.id) not in entry["orgs"]):
        return None
    return dict(entry["percent"])


def discounted_cents(amount_cents: int, percent: int) -> int:
    return round(amount_cents * (100 - percent) / 100)


async def stripe_coupon_for(code: str, pack_key: str, percent: int, price_id: str) -> str:
    """A Stripe coupon (no customer-facing code) for this code's discount on this pack's product. Reused."""
    from app.services.billing import stripe_api

    s = stripe_api._client()
    coupon_id = f"bs_code_{code}_{pack_key}_{percent}"
    try:
        await stripe_api._run(s.Coupon.retrieve, coupon_id)
    except s.error.InvalidRequestError:
        price = await stripe_api.retrieve_price(price_id)
        await stripe_api._run(s.Coupon.create, id=coupon_id, percent_off=percent, duration="once",
                              name=f"Code {code} · {percent}% off",
                              applies_to={"products": [price["product"]]} if price and price.get("product") else None,
                              metadata={"blacksync": "app_code", "code": code})
    return coupon_id



MAXWELL_ORG = "c001622a-1c9c-45a2-a9fc-2fedbd0fc921"
MAXWELL_STRIPE: dict = {}


async def ensure_maxwell_stripe_code() -> dict:
    """MAXWELL as a real Stripe promotion code too (Stripe's checkout box upper-cases what's typed, and a code typed
    there must exist in Stripe): 30% off any credit pack, only for Maxwell's Stripe customer. Safe to rerun."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.services.billing import catalog, purchases, stripe_api

    if not stripe_api.ready():
        return MAXWELL_STRIPE
    async with AsyncSessionLocal() as db:
        org = await db.get(Organization, uuid.UUID(MAXWELL_ORG))
        if org is None:
            return MAXWELL_STRIPE
        customer = await purchases.ensure_customer(db, org)
        await db.commit()
    products = []
    for key in ("credits_75", "credits_500", "credits_1000"):
        price = await stripe_api.retrieve_price(catalog.CREDIT_PACKS[key]["price_id"])
        if price and price.get("product") and price["product"] not in products:
            products.append(price["product"])
    made = await stripe_api.ensure_percent_promo(code="MAXWELL", percent_off=30, product_ids=products, expires_at=None,
                                                 name="Maxwell · 30% off credit packs", customer=customer)
    MAXWELL_STRIPE.update(code=made["code"], active=made["active"], percent_off=made["percent_off"],
                          products=len(products), customer_only=True)
    return MAXWELL_STRIPE
