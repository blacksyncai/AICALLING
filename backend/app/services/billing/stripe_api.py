"""
Thin async wrapper around the Stripe SDK. Every Stripe call in the app goes
through here (tests replace these functions). The secret key never leaves the
backend; nothing returned here includes it.
"""

from __future__ import annotations

import asyncio
from functools import partial

import structlog

from app.config import settings

log = structlog.get_logger(__name__)


# Managed Payments (Stripe as merchant of record) needs 2025-03-31.basil or newer.
# Handlers read both the old and new shapes (period end on items, invoice.parent).
API_VERSION = "2025-03-31.basil"
# Software as a service — business use. Required on every product sold under Managed Payments.
SAAS_TAX_CODE = "txcd_10103001"


class StripeNotConfigured(RuntimeError):
    pass


def secret_key() -> str:
    """STRIPE_SECRET_KEY from the environment, else the key an admin connected in the portal."""
    from app.services import secret_store

    return settings.stripe_secret_key or secret_store.get("stripe_secret_key")


def webhook_secret() -> str:
    from app.services import secret_store

    return settings.stripe_webhook_secret or secret_store.get("stripe_webhook_secret")


def ready() -> bool:
    return bool(secret_key())


def publishable_key() -> str:
    """The public key the in-app card form loads Stripe with (STRIPE_PUBLISHABLE_KEY, else saved in the admin portal)."""
    from app.services import secret_store

    return (settings.stripe_publishable_key or secret_store.get("stripe_publishable_key") or "").strip()


def key_mode(key: str) -> str | None:
    return "live" if "_live_" in (key or "") else ("test" if "_test_" in (key or "") else None)


def in_app_ready() -> bool:
    """Cards can be added and charged inside the app: both keys set, and from the same Stripe mode."""
    pk = publishable_key()
    return bool(pk and ready() and key_mode(pk) == key_mode(secret_key()))


def _client():
    import stripe

    if not secret_key():
        raise StripeNotConfigured("Stripe isn't connected yet.")
    stripe.api_key = secret_key()
    stripe.api_version = API_VERSION
    stripe.max_network_retries = 2  # safe: the SDK sends idempotency keys on retried POSTs
    return stripe


async def _run(fn, *args, **kwargs):
    return await asyncio.to_thread(partial(fn, *args, **kwargs))


def _plain(obj) -> dict:
    return obj.to_dict_recursive() if hasattr(obj, "to_dict_recursive") else dict(obj)


# ── Catalog ───────────────────────────────────────────────────────────────────


async def prices_by_lookup_keys(keys: list[str]) -> dict[str, dict]:
    s = _client()
    out: dict[str, dict] = {}
    for i in range(0, len(keys), 10):  # Stripe accepts up to 10 lookup keys per request
        res = await _run(s.Price.list, lookup_keys=keys[i:i + 10], active=True, limit=100)
        for p in res.auto_paging_iter():
            out[p["lookup_key"]] = _plain(p)
    return out


async def retrieve_price(price_id: str) -> dict | None:
    s = _client()
    try:
        return _plain(await _run(s.Price.retrieve, price_id))
    except s.error.InvalidRequestError:
        return None


async def list_recurring_prices() -> list[dict]:
    s = _client()
    res = await _run(s.Price.list, active=True, type="recurring", limit=100, expand=["data.product"])
    return [_plain(p) for p in res.auto_paging_iter()]


async def create_price(*, name: str, amount_cents: int, lookup_key: str, recurring_interval: str | None,
                       product_id: str | None = None) -> dict:
    """Admin-approved creation of a missing catalog item (product + price, or a price on an existing product)."""
    s = _client()
    if not product_id:
        product = await _run(s.Product.create, name=name, metadata={"blacksync": "catalog"}, tax_code=SAAS_TAX_CODE,
                             idempotency_key=f"bs-product-{lookup_key}")
        product_id = product["id"]
    kwargs = {"product": product_id, "unit_amount": amount_cents, "currency": "usd", "lookup_key": lookup_key}
    if recurring_interval:
        kwargs["recurring"] = {"interval": recurring_interval}
    return _plain(await _run(s.Price.create, idempotency_key=f"bs-price-{lookup_key}", **kwargs))


# ── Customers, checkout, portal ───────────────────────────────────────────────


async def create_customer(*, org_id: str, name: str, email: str | None) -> str:
    s = _client()
    c = await _run(s.Customer.create, name=name, email=email or None, metadata={"org_id": org_id},
                   idempotency_key=f"bs-customer-{org_id}")
    return c["id"]


async def create_checkout_session(**kwargs) -> dict:
    s = _client()
    return _plain(await _run(s.checkout.Session.create, **kwargs))


async def create_portal_session(*, customer: str, return_url: str) -> str:
    s = _client()
    return (await _run(s.billing_portal.Session.create, customer=customer, return_url=return_url))["url"]


async def default_payment_method(customer: str) -> dict | None:
    """The customer's default card (from invoice settings, else the newest attached card)."""
    s = _client()
    cust = await _run(s.Customer.retrieve, customer, expand=["invoice_settings.default_payment_method"])
    pm = (cust.get("invoice_settings") or {}).get("default_payment_method")
    if not pm:
        pms = await _run(s.PaymentMethod.list, customer=customer, type="card", limit=1)
        pm = pms["data"][0] if pms["data"] else None
    if not pm:
        return None
    pm = _plain(pm)
    card = pm.get("card") or {}
    return {"id": pm["id"], "brand": card.get("brand"), "last4": card.get("last4"),
            "exp_month": card.get("exp_month"), "exp_year": card.get("exp_year")}


async def charge_off_session(*, customer: str, payment_method: str, amount_cents: int, idempotency_key: str,
                             metadata: dict, description: str) -> dict:
    """Charge a saved card without the customer present (auto-recharge). Returns the PaymentIntent."""
    s = _client()
    try:
        pi = await _run(s.PaymentIntent.create, amount=amount_cents, currency="usd", customer=customer,
                        payment_method=payment_method, off_session=True, confirm=True, metadata=metadata,
                        description=description, idempotency_key=idempotency_key)
        return _plain(pi)
    except s.error.CardError as exc:
        err = exc.error
        return {"id": getattr(err, "payment_intent", {}).get("id") if getattr(err, "payment_intent", None) else None,
                "status": "failed", "error": err.message if err else str(exc)}


# ── Saved cards and in-app payments ───────────────────────────────────────────


def _card_out(pm: dict, default_id: str | None) -> dict:
    card = pm.get("card") or {}
    return {"id": pm["id"], "brand": card.get("brand"), "last4": card.get("last4"), "exp_month": card.get("exp_month"),
            "exp_year": card.get("exp_year"), "wallet": (card.get("wallet") or {}).get("type"),
            "default": pm["id"] == default_id}


def _same_card(pm: dict) -> tuple:
    """Apple Pay / Link save a fresh payment method each time; the card behind them is the same."""
    card = pm.get("card") or {}
    return (card.get("fingerprint") or f"{card.get('brand')}:{card.get('last4')}", card.get("exp_month"), card.get("exp_year"))


def dedupe_cards(pms: list[dict], default_id: str | None) -> list[dict]:
    """One row per real card (the default copy wins, else the newest), the default flagged."""
    picked: dict[tuple, dict] = {}
    for pm in pms:  # Stripe lists newest first
        key = _same_card(pm)
        if key not in picked or pm["id"] == default_id:
            picked[key] = pm
    cards = [_card_out(pm, default_id) for pm in picked.values()]
    if cards and not any(c["default"] for c in cards):
        cards[0]["default"] = True  # what auto-recharge falls back to
    return cards


async def _customer_cards(s, customer: str) -> list[dict]:
    pms = await _run(s.PaymentMethod.list, customer=customer, type="card", limit=50)
    return [_plain(pm) for pm in pms["data"]]


async def list_cards(customer: str) -> list[dict]:
    s = _client()
    cust = _plain(await _run(s.Customer.retrieve, customer))
    default_id = (cust.get("invoice_settings") or {}).get("default_payment_method")
    return dedupe_cards(await _customer_cards(s, customer), default_id)


async def create_setup_intent(customer: str) -> str:
    """A client secret for the in-app card form to save a card for later charges."""
    s = _client()
    si = await _run(s.SetupIntent.create, customer=customer, usage="off_session", payment_method_types=["card"],
                    metadata={"source": "in_app"})
    return si["client_secret"]


async def _own_card(s, customer: str, payment_method: str) -> dict:
    pm = _plain(await _run(s.PaymentMethod.retrieve, payment_method))
    if pm.get("customer") != customer:
        raise ValueError("That card isn't on this account.")
    return pm


async def set_default_card(customer: str, payment_method: str) -> None:
    s = _client()
    await _own_card(s, customer, payment_method)
    await _run(s.Customer.modify, customer, invoice_settings={"default_payment_method": payment_method})


async def remove_card(customer: str, payment_method: str) -> None:
    """Removes the card and its hidden duplicates, so the same card doesn't reappear."""
    s = _client()
    pm = await _own_card(s, customer, payment_method)
    key = _same_card(pm)
    ids = {p["id"] for p in await _customer_cards(s, customer) if _same_card(p) == key} | {payment_method}
    for pid in ids:
        await _run(s.PaymentMethod.detach, pid)


async def charge_on_session(*, customer: str, payment_method: str, amount_cents: int, idempotency_key: str,
                            metadata: dict, description: str) -> dict:
    """Charge a saved card with the customer in the app. A bank check (3-D Secure) comes back as
    requires_action with a client_secret the browser finishes; a decline comes back as status failed."""
    s = _client()
    try:
        pi = await _run(s.PaymentIntent.create, amount=amount_cents, currency="usd", customer=customer,
                        payment_method=payment_method, payment_method_types=["card"], confirm=True,
                        metadata=metadata, description=description, idempotency_key=idempotency_key)
        return _plain(pi)
    except s.error.CardError as exc:
        err = exc.error
        pi = getattr(err, "payment_intent", None)
        return {"id": pi.get("id") if pi else None, "status": "failed", "error": err.message if err else str(exc)}


async def retrieve_payment_intent(pi_id: str) -> dict:
    s = _client()
    return _plain(await _run(s.PaymentIntent.retrieve, pi_id))


# ── Subscriptions & invoices ──────────────────────────────────────────────────


async def retrieve_subscription(sub_id: str) -> dict:
    s = _client()
    return _plain(await _run(s.Subscription.retrieve, sub_id))


async def preview_plan_change(*, customer: str, subscription: dict, item_id: str, new_price: str) -> dict:
    s = _client()
    inv = await _run(s.Invoice.create_preview, customer=customer, subscription=subscription["id"],
                     subscription_details={"items": [{"id": item_id, "price": new_price}],
                                           "proration_behavior": "create_prorations"})
    return _plain(inv)


async def change_plan(*, subscription_id: str, item_id: str, new_price: str, idempotency_key: str) -> dict:
    s = _client()
    return _plain(await _run(s.Subscription.modify, subscription_id, items=[{"id": item_id, "price": new_price}],
                             proration_behavior="create_prorations", idempotency_key=idempotency_key))


async def set_cancel_at_period_end(subscription_id: str, cancel: bool) -> dict:
    s = _client()
    return _plain(await _run(s.Subscription.modify, subscription_id, cancel_at_period_end=cancel))


async def set_item_quantity(*, subscription_id: str, item_id: str | None, price_id: str, quantity: int,
                            idempotency_key: str, payment_behavior: str | None = None) -> dict:
    """Add/update/remove a quantity add-on item (phone numbers, agent slots). Returns the subscription.

    With payment_behavior="error_if_incomplete" the prorated amount is invoiced and charged now, and the
    change is refused if that payment fails — used when the customer is adding something."""
    s = _client()
    if item_id and quantity <= 0:
        items = [{"id": item_id, "deleted": True}]
    elif item_id:
        items = [{"id": item_id, "quantity": quantity}]
    elif quantity > 0:
        items = [{"price": price_id, "quantity": quantity}]
    else:
        return await retrieve_subscription(subscription_id)
    extra = {"proration_behavior": "create_prorations"}
    if payment_behavior:
        extra = {"proration_behavior": "always_invoice", "payment_behavior": payment_behavior}
    return _plain(await _run(s.Subscription.modify, subscription_id, items=items, idempotency_key=idempotency_key, **extra))


async def set_phone_quantity(*, subscription_id: str, item_id: str | None, price_id: str, quantity: int,
                             idempotency_key: str, payment_behavior: str | None = None) -> dict:
    return await set_item_quantity(subscription_id=subscription_id, item_id=item_id, price_id=price_id,
                                   quantity=quantity, idempotency_key=idempotency_key, payment_behavior=payment_behavior)


async def create_quote_invoice(*, customer: str, amount_cents: int, description: str, metadata: dict,
                               idempotency_key: str, days_until_due: int = 7) -> dict:
    """A one-off invoice (custom build, extra Managed work) the customer pays from Stripe's hosted page."""
    s = _client()
    inv = await _run(s.Invoice.create, customer=customer, collection_method="send_invoice",
                     days_until_due=days_until_due, metadata=metadata, description=description,
                     pending_invoice_items_behavior="exclude", idempotency_key=f"{idempotency_key}-inv")
    await _run(s.InvoiceItem.create, customer=customer, invoice=inv["id"], amount=amount_cents, currency="usd",
               description=description, metadata=metadata, idempotency_key=f"{idempotency_key}-item")
    return _plain(await _run(s.Invoice.finalize_invoice, inv["id"]))


async def upcoming_invoice(customer: str, subscription_id: str) -> dict | None:
    s = _client()
    try:
        return _plain(await _run(s.Invoice.create_preview, customer=customer, subscription=subscription_id))
    except s.error.InvalidRequestError:
        return None


async def list_invoices(customer: str, limit: int = 24) -> list[dict]:
    s = _client()
    res = await _run(s.Invoice.list, customer=customer, limit=limit)
    return [_plain(i) for i in res["data"]]


async def list_payments(customer: str, limit: int = 24) -> list[dict]:
    s = _client()
    res = await _run(s.PaymentIntent.list, customer=customer, limit=limit)
    return [_plain(p) for p in res["data"]]


async def retrieve_charge(charge_id: str) -> dict:
    s = _client()
    return _plain(await _run(s.Charge.retrieve, charge_id))


def construct_event(payload: bytes, signature: str) -> dict:
    s = _client()
    if not webhook_secret():
        raise StripeNotConfigured("The Stripe webhook isn't set up yet.")
    return _plain(s.Webhook.construct_event(payload, signature, webhook_secret()))


# ── Connecting an account from the admin portal ───────────────────────────────


async def inspect_key(key: str) -> dict:
    """Validate a secret key against Stripe without touching the configured one."""
    import stripe

    stripe.api_version = API_VERSION

    acct = await _run(stripe.Account.retrieve, api_key=key)
    acct = _plain(acct)
    settings_ = acct.get("settings") or {}
    name = ((settings_.get("dashboard") or {}).get("display_name")
            or (acct.get("business_profile") or {}).get("name") or acct.get("email") or acct.get("id"))
    return {"id": acct.get("id"), "name": name, "charges_enabled": acct.get("charges_enabled")}


async def ensure_webhook(key: str, url: str, events: list[str]) -> dict:
    """Create our webhook endpoint (replacing one we created before for the same URL). Returns id + secret."""
    import stripe

    stripe.api_version = API_VERSION

    existing = await _run(stripe.WebhookEndpoint.list, api_key=key, limit=100)
    for ep in existing.auto_paging_iter():
        if ep["url"] == url and (ep.get("metadata") or {}).get("blacksync") == "true":
            await _run(stripe.WebhookEndpoint.delete, ep["id"], api_key=key)
    ep = await _run(stripe.WebhookEndpoint.create, api_key=key, url=url, enabled_events=events,
                    description="BlackSync billing", metadata={"blacksync": "true"})
    return {"id": ep["id"], "secret": ep["secret"]}


async def delete_webhook(key: str, endpoint_id: str) -> None:
    import stripe

    try:
        await _run(stripe.WebhookEndpoint.delete, endpoint_id, api_key=key)
    except Exception as exc:  # already gone is fine
        log.warning("stripe_webhook_delete_failed", error=str(exc))


# ── Promotions ────────────────────────────────────────────────────────────────


async def ensure_percent_promo(*, code: str, percent_off: float, product_ids: list[str], expires_at: int | None,
                               name: str, customer: str | None = None) -> dict:
    """A one-use-per-checkout percentage coupon limited to these products, and a customer-facing promotion code
    for it. Idempotent: an existing coupon (same id) or active code (same text) is reused, never duplicated."""
    s = _client()
    coupon_id = f"bs_{code.lower()}"
    try:
        coupon = await _run(s.Coupon.retrieve, coupon_id)
    except s.error.InvalidRequestError:
        coupon = await _run(s.Coupon.create, id=coupon_id, percent_off=percent_off, duration="once", name=name,
                            applies_to={"products": product_ids}, metadata={"blacksync": "promo"},
                            **({"redeem_by": expires_at} if expires_at else {}))
    existing = await _run(s.PromotionCode.list, code=code, limit=1)
    if existing["data"]:
        promo = existing["data"][0]
    else:
        promo = await _run(s.PromotionCode.create, coupon=coupon_id, code=code, metadata={"blacksync": "promo"},
                           idempotency_key=f"bs-promo-{code}-{customer or 'any'}",
                           **({"expires_at": expires_at} if expires_at else {}),
                           **({"customer": customer} if customer else {}))
    return {"code": promo["code"], "active": promo["active"], "coupon": coupon_id,
            "percent_off": coupon["percent_off"], "products": product_ids, "expires_at": promo.get("expires_at")}


async def session_line_items(session_id: str) -> list[dict]:
    """What a Checkout session sold (price id and list amount per line)."""
    s = _client()
    res = await _run(s.checkout.Session.list_line_items, session_id, limit=10)
    return [_plain(i) for i in res["data"]]



async def payment_link_products(urls: list[str]) -> dict[str, list[str]]:
    """Product ids each of these payment links sells (by its buy.stripe.com URL)."""
    s = _client()
    out: dict[str, list[str]] = {}
    links = await _run(s.PaymentLink.list, active=True, limit=100)
    for link in links.auto_paging_iter():
        url = link.get("url") or ""
        if url in urls:
            items = await _run(s.PaymentLink.list_line_items, link["id"], limit=10)
            out[url] = [(i.get("price") or {}).get("product") for i in items["data"]]
    return out


async def promo_code_info(code: str) -> dict | None:
    """An active promotion code: its coupon, discount and the products it's limited to."""
    s = _client()
    found = await _run(s.PromotionCode.list, code=code, active=True, limit=1, expand=["data.coupon.applies_to"])
    if not found["data"]:
        return None
    promo = found["data"][0]
    coupon = promo["coupon"]
    return {"code": promo["code"], "coupon": coupon["id"], "percent_off": coupon.get("percent_off"),
            "products": ((coupon.get("applies_to") or {}).get("products") or []), "expires_at": promo.get("expires_at")}



async def promo_diagnostics(codes: list[str], link_urls: list[str]) -> dict:
    """Everything that decides whether Checkout accepts a code (read-only)."""
    s = _client()
    out: dict = {"codes": {}, "links": {}}
    for code in codes:
        res = await _run(s.PromotionCode.list, code=code, limit=5, expand=["data.coupon.applies_to"])
        out["codes"][code] = [{
            "id": p["id"], "active": p["active"], "livemode": p.get("livemode"), "expires_at": p.get("expires_at"),
            "max_redemptions": p.get("max_redemptions"), "times_redeemed": p.get("times_redeemed"),
            "customer": p.get("customer"), "restrictions": _plain(p.get("restrictions") or {}),
            "coupon": {"id": p["coupon"]["id"], "valid": p["coupon"].get("valid"), "percent_off": p["coupon"].get("percent_off"),
                       "amount_off": p["coupon"].get("amount_off"), "currency": p["coupon"].get("currency"),
                       "duration": p["coupon"].get("duration"), "redeem_by": p["coupon"].get("redeem_by"),
                       "applies_to": ((p["coupon"].get("applies_to") or {}).get("products"))},
        } for p in res["data"]]
    links = await _run(s.PaymentLink.list, limit=100)
    for link in links.auto_paging_iter():
        if (link.get("url") or "") in link_urls:
            out["links"][link["url"][-10:]] = {"active": link.get("active"), "livemode": link.get("livemode"),
                                               "allow_promotion_codes": link.get("allow_promotion_codes"),
                                               "currency": link.get("currency")}
    return out



async def recent_charges(days: int = 60, limit: int = 100) -> list[dict]:
    """Every charge on the Stripe account in the last `days` (newest first), with who paid (read-only)."""
    import time as _time

    s = _client()
    res = await _run(s.Charge.list, created={"gte": int(_time.time()) - days * 86400}, limit=min(limit, 100),
                     expand=["data.customer"])
    out = []
    for c in res["data"]:
        cust = c.get("customer") if isinstance(c.get("customer"), dict) else {}
        bd = c.get("billing_details") or {}
        out.append({
            "id": c["id"], "created": c["created"], "amount_cents": c.get("amount"), "currency": c.get("currency"),
            "status": c.get("status"), "paid": c.get("paid"), "refunded_cents": c.get("amount_refunded") or 0,
            "name": bd.get("name") or cust.get("name") or "", "description": c.get("description") or "",
            "email": bd.get("email") or c.get("receipt_email") or cust.get("email") or "",
            "customer": cust.get("id") or (c.get("customer") if isinstance(c.get("customer"), str) else None),
            "receipt_url": c.get("receipt_url"),
        })
    return out
