"""Black Friday credit-pack codes: 30% on the 75-credit pack, 35% on the 500 and 1,000 packs."""
import asyncio

from app.services import call_corrections as cc
from app.services.billing import stripe_api


def test_codes_target_the_right_packs(monkeypatch):
    made = []
    prices = {"price_1UPKcKR0Rid8tnhHK5Hgkfc5": "prod_75", "price_1UPKcPR0Rid8tnhHKkgMDP69": "prod_500",
              "price_1UPKcRR0Rid8tnhHrol6d9g3": "prod_1000"}

    async def fake_price(pid):
        return {"id": pid, "product": prices[pid]}

    async def fake_promo(**kw):
        made.append(kw)
        return {"code": kw["code"], "active": True, "coupon": "c", "percent_off": kw["percent_off"],
                "products": kw["product_ids"], "expires_at": kw["expires_at"]}

    monkeypatch.setattr(stripe_api, "ready", lambda: True)
    monkeypatch.setattr(stripe_api, "retrieve_price", fake_price)
    monkeypatch.setattr(stripe_api, "ensure_percent_promo", fake_promo)

    async def link_products(urls):
        return {urls[0]: ["prod_75"], urls[1]: ["prod_link_500"], urls[2]: ["prod_1000"]}

    async def no_promo(code):
        return None

    monkeypatch.setattr(stripe_api, "payment_link_products", link_products)
    monkeypatch.setattr(stripe_api, "promo_code_info", no_promo)

    async def diag(codes, urls):
        return {}

    monkeypatch.setattr(stripe_api, "promo_diagnostics", diag)
    cc.BLACK_FRIDAY_RESULT.clear()
    result = asyncio.run(cc.create_black_friday_codes())
    assert [(m["code"], m["percent_off"], m["product_ids"]) for m in made] == [
        ("BF30", 30, ["prod_75"]), ("BF35", 35, ["prod_1000", "prod_500", "prod_link_500"]),
        ("BLACKFRIDAY30", 30, ["prod_75"]), ("BLACKFRIDAY35", 35, ["prod_1000", "prod_500"])]
    assert result["BF35"]["covers_links"] and result["BF30"]["created"]
    assert all(m["expires_at"] == cc.BLACK_FRIDAY_ENDS for m in made) and result["shared_product"] is False


def _session(sid, **kw):
    return {"id": sid, "mode": "payment", "payment_status": "paid", "payment_link": "plink_1",
            "amount_total": 9035, "payment_intent": f"pi_{sid}", "customer": None, **kw}


def test_payment_link_purchase_adds_credits_and_skip_traces(client, monkeypatch):
    import uuid

    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.services.billing import promos, webhooks
    from tests.test_accounts import _new_account

    async def items(sid):
        return [{"price": {"id": "price_link_500", "unit_amount": 13900}}]

    monkeypatch.setattr(stripe_api, "session_line_items", items)
    alerts = []

    async def fake_alert(session, pack):
        alerts.append(session["id"])

    monkeypatch.setattr(promos, "_tell_sales", fake_alert)
    org, email = _new_account(client, name="Link Buyer")
    org_id = uuid.UUID(org["id"])

    async def run():
        async with AsyncSessionLocal() as db:
            o = await db.get(Organization, org_id)
            await promos.grant_free_skip_traces(db, o)  # got the email: 20 free
            await promos.grant_free_skip_traces(db, o)  # never twice
            # Bought the 500 pack through a link carrying their account id; the webhook arrives twice.
            for _ in range(2):
                await webhooks._checkout(db, "checkout.session.completed",
                                         _session(f"cs_{uuid.uuid4().hex[:6]}" if _ == 9 else "cs_link1",
                                                  client_reference_id=str(org_id)))
            # Matched by the buyer's email when the link has no account id.
            await webhooks._checkout(db, "checkout.session.completed",
                                     _session("cs_link2", customer_details={"email": email.upper()}))
            # Nobody we know: no credits, sales is told.
            await webhooks._checkout(db, "checkout.session.completed",
                                     _session("cs_link3", customer_details={"email": "stranger@nowhere.dev"}))
            await db.refresh(o)
            return o.credits_balance, o.lead_credits_balance

    balance, skip = asyncio.run(run())
    assert balance == 1000  # two 500 packs (each session once), nothing for the stranger
    assert skip == 50  # 20 free + 30 more for buying, once
    assert alerts == ["cs_link3"]



def test_sale_priced_links_are_recognized():
    from app.services.billing.promos import _PACK_BY_AMOUNT

    assert (_PACK_BY_AMOUNT[2030], _PACK_BY_AMOUNT[9035], _PACK_BY_AMOUNT[16900]) == (
        "credits_75", "credits_500", "credits_1000")
