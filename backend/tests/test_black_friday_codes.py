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
    cc.BLACK_FRIDAY_RESULT.clear()
    result = asyncio.run(cc.create_black_friday_codes())
    assert [(m["code"], m["percent_off"], m["product_ids"]) for m in made] == [
        ("BLACKFRIDAY30", 30, ["prod_75"]), ("BLACKFRIDAY35", 35, ["prod_1000", "prod_500"])]
    assert all(m["expires_at"] == cc.BLACK_FRIDAY_ENDS for m in made) and result["shared_product"] is False
