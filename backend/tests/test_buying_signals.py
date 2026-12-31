"""Buying signals: customer steps toward buying credits, the admin timeline and the sales alerts."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from tests.test_accounts import _login, _new_account


def test_steps_timeline_and_alerts(client, make_client):
    from app.database import AsyncSessionLocal
    from app.models.account import CreditTransaction, Organization
    from app.models.billing import Purchase

    org, email = _new_account(client, name="Buyer Co", credits=100)
    c = _login(make_client, email)
    for ev in ("login", "login", "billing_viewed", "credit_packs_viewed"):
        assert c.post("/api/track", json={"event": ev}).status_code == 204
    assert c.post("/api/track", json={"event": "credit_pack_selected", "pack": "credits_500"}).status_code == 204
    assert c.post("/api/track", json={"event": "read_everything"}).status_code == 400

    # A BlackSync admin looking around the account records nothing.
    admin = make_client()
    admin.post("/api/auth/login", json={"email": "admin@test.dev", "password": "admin-pass-123"})
    admin.post("/api/admin/unlock", json={"password": "portal-pass-456"})
    assert admin.post("/api/auth/switch-org", json={"org_id": org["id"]}).status_code == 200
    admin.post("/api/track", json={"event": "billing_viewed"})
    admin.post("/api/auth/switch-org", json={"org_id": None})

    oid = uuid.UUID(org["id"])

    async def checkout_and_burn():
        async with AsyncSessionLocal() as db:
            db.add(Purchase(org_id=oid, kind="credit_pack", pack_key="credits_500", amount_cents=13900, credits=500,
                            status="pending", created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
            o = await db.get(Organization, oid)
            o.credits_balance = 30
            db.add(CreditTransaction(org_id=oid, amount=-140, balance_after=30, kind="usage", note="calls"))
            await db.commit()

    asyncio.run(checkout_and_burn())

    events = client.get(f"/api/admin/orgs/{org['id']}/buying-timeline").json()["events"]
    kinds = [e["kind"] for e in events]
    assert kinds.count("login") == 1 and kinds.count("billing_viewed") == 1  # repeats within 30 min are one
    assert {"credit_packs_viewed", "credit_pack_selected", "checkout_started", "checkout_abandoned"} <= set(kinds)
    assert events[0]["label"] and any(e["user"] == email for e in events)

    alerts = [a for a in client.get("/api/admin/buying-signals").json()["alerts"] if a["org_id"] == org["id"]]
    assert {a["kind"] for a in alerts} == {"checkout_abandoned", "low_credits", "viewed_no_buy"}
    assert c.get("/api/admin/buying-signals").status_code in (401, 403)  # customers never see these

    async def pay():
        async with AsyncSessionLocal() as db:
            db.add(Purchase(org_id=oid, kind="credit_pack", pack_key="credits_500", amount_cents=13900, credits=500,
                            status="paid", fulfilled_at=datetime.now(timezone.utc)))
            (await db.get(Organization, oid)).credits_balance = 530
            await db.commit()

    asyncio.run(pay())
    alerts = [a for a in client.get("/api/admin/buying-signals").json()["alerts"] if a["org_id"] == org["id"]]
    assert alerts == []
    assert "checkout_completed" in [e["kind"] for e in client.get(f"/api/admin/orgs/{org['id']}/buying-timeline").json()["events"]]
