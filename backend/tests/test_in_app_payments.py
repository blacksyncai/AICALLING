"""In-app payments: saved cards, one-click credit packs and lead balance, bank checks, declines, never granted twice."""

import uuid

import pytest

from app.config import settings
from app.services.billing import stripe_api
from tests.test_billing import _account, _balance, _hook, stripe  # noqa: F401  (stripe is a fixture)


@pytest.fixture
def in_app(stripe, monkeypatch):  # noqa: F811
    st = stripe
    st.in_app = []
    st.next_status = "succeeded"
    st.intents = {}
    st.cards = [{"id": "pm_1", "brand": "visa", "last4": "4242", "exp_month": 1, "exp_year": 2030, "wallet": None,
                 "default": True}]

    async def charge_on_session(**kw):
        st.in_app.append(kw)
        pid = f"pi_{uuid.uuid4().hex[:10]}"
        if st.next_status == "failed":
            return {"id": pid, "status": "failed", "error": "Your card was declined."}
        pi = {"id": pid, "status": st.next_status, "client_secret": f"{pid}_secret", "metadata": kw["metadata"],
              "customer": kw["customer"]}
        st.intents[pid] = pi
        return pi

    async def retrieve_payment_intent(pid):
        return st.intents[pid]

    async def list_cards(cid):
        return st.cards

    async def create_setup_intent(cid):
        return "seti_123_secret_abc"

    async def set_default_card(cid, pm):
        if pm not in [c["id"] for c in st.cards]:
            raise ValueError("That card isn't on this account.")
        for c in st.cards:
            c["default"] = c["id"] == pm

    async def remove_card(cid, pm):
        if pm not in [c["id"] for c in st.cards]:
            raise ValueError("That card isn't on this account.")
        st.cards = [c for c in st.cards if c["id"] != pm]

    for name, fn in list(locals().items()):
        if callable(fn) and hasattr(stripe_api, name):
            monkeypatch.setattr(stripe_api, name, fn)
    monkeypatch.setattr(settings, "stripe_publishable_key", "pk_test_fake")
    return st


def test_off_until_the_publishable_key_is_set(client, make_client, stripe, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_publishable_key", "")
    org, c = _account(client, make_client, "No PK Co")
    pm = c.get("/api/billing/payment-methods").json()
    assert pm["enabled"] is False and pm["publishable_key"] is None
    assert c.post("/api/billing/pay", json={"kind": "credit_pack", "key": "credits_500"}).status_code == 409
    # A live publishable key with a test secret key is a mismatch: still off.
    monkeypatch.setattr(settings, "stripe_publishable_key", "pk_live_wrongmode")
    assert c.get("/api/billing/payment-methods").json()["enabled"] is False


def test_pay_with_saved_card_grants_once(client, make_client, in_app):
    org, c = _account(client, make_client, "In App Co")
    assert c.get("/api/billing/payment-methods").json()["cards"] == []  # no Stripe customer yet
    assert c.post("/api/billing/payment-methods/setup").json()["client_secret"].startswith("seti_")
    pm = c.get("/api/billing/payment-methods").json()
    assert pm["enabled"] and pm["publishable_key"] == "pk_test_fake" and pm["cards"][0]["last4"] == "4242"

    r = c.post("/api/billing/pay", json={"kind": "credit_pack", "key": "credits_500"})
    assert r.status_code == 200 and r.json()["status"] == "paid", r.text
    charge = in_app.in_app[-1]
    assert charge["amount_cents"] == 13900 and charge["payment_method"] == "pm_1"
    assert charge["metadata"]["purchase_type"] == "in_app" and charge["idempotency_key"].startswith("bs-inapp-")
    assert _balance(c) == 500
    # Stripe's webhook for the same charge doesn't grant it again.
    pi = in_app.intents[next(iter(in_app.intents))]
    _hook(client, "payment_intent.succeeded", {**pi, "status": "succeeded"})
    assert _balance(c) == 500
    assert c.get(f"/api/billing/purchases/{r.json()['purchase_id']}").json()["status"] == "paid"


def test_bank_check_then_confirm(client, make_client, in_app):
    org, c = _account(client, make_client, "3DS Co")
    in_app.next_status = "requires_action"
    r = c.post("/api/billing/pay", json={"kind": "credit_pack", "key": "credits_500"}).json()
    assert r["status"] == "requires_action" and r["client_secret"].endswith("_secret")
    assert _balance(c) == 0
    # The browser says it's done, but Stripe still says no: nothing granted.
    assert c.post(f"/api/billing/pay/{r['purchase_id']}/confirm").json()["status"] == "requires_action"
    assert _balance(c) == 0
    pid = next(iter(in_app.intents))
    in_app.intents[pid]["status"] = "succeeded"
    assert c.post(f"/api/billing/pay/{r['purchase_id']}/confirm").json()["status"] == "paid"
    assert c.post(f"/api/billing/pay/{r['purchase_id']}/confirm").json()["status"] == "paid"
    _hook(client, "payment_intent.succeeded", in_app.intents[pid])
    assert _balance(c) == 500


def test_decline_charges_nothing(client, make_client, in_app):
    org, c = _account(client, make_client, "Declined In App Co")
    in_app.next_status = "failed"
    r = c.post("/api/billing/pay", json={"kind": "credit_pack", "key": "credits_500"})
    assert r.status_code == 402 and "declined" in r.text.lower()
    assert _balance(c) == 0


def test_lead_balance_and_card_management(client, make_client, in_app):
    org, c = _account(client, make_client, "Lead Funds Co")
    r = c.post("/api/billing/pay", json={"kind": "lookup_funds", "key": "lookup_10"})
    assert r.status_code == 200 and r.json()["status"] == "paid", r.text
    assert c.get("/api/billing/lookups").json()["balance_cents"] >= 1000
    in_app.cards.append({"id": "pm_2", "brand": "mastercard", "last4": "4444", "exp_month": 2, "exp_year": 2031,
                         "wallet": None, "default": False})
    out = c.post("/api/billing/payment-methods/pm_2/default").json()
    assert [x["id"] for x in out["cards"] if x["default"]] == ["pm_2"]
    assert c.post("/api/billing/payment-methods/pm_nope/default").status_code == 404
    out = c.delete("/api/billing/payment-methods/pm_1").json()
    assert [x["id"] for x in out["cards"]] == ["pm_2"]


def test_admin_publishable_key_must_match_mode(client, stripe, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_publishable_key", "")
    r = client.post("/api/admin/billing/stripe/publishable", json={"publishable_key": "pk_live_" + "x" * 20})
    assert r.status_code == 400 and "test" in r.json()["detail"]
    r = client.post("/api/admin/billing/stripe/publishable", json={"publishable_key": "sk_test_" + "x" * 20})
    assert r.status_code == 400


def test_saved_wallet_cards_show_once():
    from app.services.billing.stripe_api import dedupe_cards

    def pm(i, fp, last4="2291", exp=(10, 2029), wallet="apple_pay"):
        return {"id": i, "card": {"fingerprint": fp, "brand": "visa", "last4": last4, "exp_month": exp[0],
                                  "exp_year": exp[1], "wallet": {"type": wallet}}}

    rows = [pm("pm_5", "A"), pm("pm_4", "A"), pm("pm_3", "A"), pm("pm_2", "B", "2465", (9, 2029)), pm("pm_1", "A")]
    cards = dedupe_cards(rows, "pm_3")
    assert [c["id"] for c in cards] == ["pm_3", "pm_2"]
    assert cards[0]["default"] and not cards[1]["default"]
    cards = dedupe_cards(rows, None)
    assert [c["id"] for c in cards] == ["pm_5", "pm_2"] and cards[0]["default"]
